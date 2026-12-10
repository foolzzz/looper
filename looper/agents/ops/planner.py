"""The Planner's platform tools: one task's Planner chooses its Workers' and Reviewers' Agent Profiles, changes
its task's concurrency (Manager tools RFC, section 8.3, decisions 9 and 10) and, where its project lets it, defines
the roles its steps run as (Planner-defined roles RFC).

``looper serve`` makes one ``PlannerOps``. A Planner gets a token of its own
when it starts (``issue``), good for its task only, and its MCP entry carries
it as the Manager's does (``library_with_server``: ``looper mcp-server`` with
``LOOPER_AGENT_URL`` and ``LOOPER_AGENT_TOKEN``). The token stops working when
that Planner stops (``revoke``: its task ended, or a new Planner replaced it),
before its task shows as ended (``revoke_task``), and, whatever that order, at
every request once its task has ended (``works``). Tokens start with ``TOKEN_PREFIX``, so the
endpoint (``/api/agent/v1/``, ``http_server``) tells a Planner's from the
Manager's before it checks one; they are kept in memory as hashes and never
logged.

- **Scope.** A call acts on its token's task: one naming another task is
  ``forbidden``, and so is any call once the task has ended. The Manager's
  tools are not the Planner's (``forbidden``), nor the Planner's the Manager's.
- **Turns.** ``read`` runs in any turn; ``write`` only in a turn Looper sent
  the Planner (``begin_turn``/``end_turn``), never in one its Claude runs on
  its own (after background work ends). A memory closeout turn is read only
  (``set_read_only``): its listing omits every tool that is not ``read``, and
  calling one is refused. Proposals are stored after the turn, for the operator
  to confirm.
- **Profiles.** ``looper_task_profile_set`` chooses, from the profiles the
  project lets its Planners choose (``projects.choosable_profiles``: its list,
  ``project_allowed_profiles``, or every registered profile while the list is
  empty, the default), the profile of the task's Workers or Reviewers for the
  rest of the task or for one step, and writes a ``profile_choice`` journal
  entry with it (``task_planner_profiles``). The WorkerPool reads it when the
  role's next run starts (``agent_settings.Layer.PLANNER_TASK``, ``PLANNER_STEP``),
  and only while the project still allows the profile. No confirmation: the project's setting
  (an empty list included) is the maintainer's consent in advance. A choice
  overridden by the task or the step's task role is refused before writing.
- **Concurrency.** ``looper_task_concurrency`` changes the task's own Worker
  and Reviewer limits, through the Manager's code
  (``concurrency.set_task_limits``), at once; each change is a
  ``concurrency_change`` journal entry, and a task asked for in Telegram or
  Lark tells that chat (``task_notice``). Concurrency is per task: there is no
  project limit to change.
- **Roles.** With its project's ``planner_roles`` ``on``, ``looper_task_roles``
  and ``looper_task_role_set`` are listed too (``ROLE_TOOLS``; elsewhere they
  are refused): a role is a kind, a role prompt, a harness and a profile from
  the project's list (``task_roles``). Each change is a new version, with a
  ``role_defined`` journal entry; a step's attempt runs the version current
  when it starts.
- **The room.** With its project's agent room on (the default), the room's
  tools are listed too (``ops.room``: the roster, posting, the inbox and the
  history), acting as the seat ``planner``; elsewhere they are refused.
- **The knowledge vault.** With its project's knowledge vault on and configured,
  its read and write tools are listed too (``ops.vault``); elsewhere they are refused.
- **Explorers.** With its project's ``subagents`` on, ``looper_agent_spawn``, ``looper_agent_wait`` and
  ``looper_agent_cancel`` are listed too (``ops.subagents``): spawn and cancel only in Looper's turn, results by
  wait, in the room or in the next turn; elsewhere they are refused.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import asyncpg

from ...db import activity as db_activity, agent_setting_layers as db_layers, plans as db_plans
from ...db import projects as db_projects, role_templates as db_templates, steps as db_steps
from ...db import task_roles as db_roles, tasks as db_tasks
from .. import vault
from . import vault as vault_ops
from .vault import TOOL_NAMES as VAULT_TOOL_NAMES, VaultUsage
from ..agent_settings import CONCURRENCY_MAX, EMPTY_LAYER, PLANNER_CHOICE_ROLES, AgentType, Layer, index_layers
from ..agent_settings import LayerValues, resolve
from ..message import MessageEnvelope, MessageType, channel_address, planner_address
from ..project_execution import ProjectExecution
from ..projects import EDITABLE_STATUSES, allowed_profile_view, choosable_profiles
from ..task_roles import NOT_ALLOWED, RoleError, RoleForbidden, RoleKind, TaskRole, Via, allowed_profile
from ..task_roles import check_definition
from ..task_roles import ITEMS_MAX, check_items, review_role_keys, role_items, role_key
from ..task_notice import Notice, NotifyTarget, notify_channel, task_link_line
from ..tiers.journal import SUMMARY_MAX_CHARS, JournalKind, clip
from ..tiers.worker import recheck_limits
from . import ErrorCode, OpError, Risk, Tool, check_arguments
from .concurrency import COUNTS, NOTE, limits_argument, set_task_limits, shown
from . import subagents as subagent_ops
from .room import TOOL_NAMES as ROOM_TOOL_NAMES, normalize_room_arguments, run_tool as run_room_tool
from .room import tools_for as room_tools_for
from .service import MANAGER_TOOLS, library_with_server, server_config
from ..room import PLANNER_ROOM_GUIDE, MemberKind, Seat

logger = logging.getLogger(__name__)

# How a Planner's token starts ('.' is not in a Manager token's alphabet).
TOKEN_PREFIX = "planner."
# A step that ended takes no choice.
_ENDED_STEPS = ("verified", "skipped", "failed")

REASON_MAX_CHARS = 500

# How the Planner uses its tools: after its reply contract, in every Planner's system prompt that has them.
TOOLS_GUIDE = """\
## Your tools (Looper's MCP server; they act on this task only)
They change settings, never the plan: your replies' JSON still decides the
steps.
- looper_task_profiles: the Agent Profiles this task's project lets you choose
  for its Workers and Reviewers (model, price per million tokens), and what
  each role runs now. A project may restrict the choice to a list; without
  one, any profile that can run the role is allowed.
- looper_task_profile_set: run the Workers or the Reviewers ("role") on one
  of those profiles ("profile_id"): without "step" for the rest of the task,
  with "step" (a step's id in your plan) for that step and each of its
  retries; profile_id null clears your choice. Use it when the requirement
  or the user asks for it, when a step needs a stronger model (a hard step, or
  one that failed for lack of skill), or a cheaper one for routine steps. It
  applies to the runs that start after the call: call it before the reply that
  dispatches the step (the plan, a retry, a replan); a run already started
  keeps its own. Before your plan exists only the rest of the task can be
  chosen; a step not started yet can be chosen in a later turn. You never
  choose the Planner's own profile. Refused if the user's task choice or a
  step's task role pins the profile. For a pin from a role you defined, with
  this project's role tools enabled, define a new version with
  looper_task_role_set and profile_id. For the user's task choice, a workflow,
  task-template or user-edited role, or with role tools off, the operator can
  change it in the dashboard (task → Roles), or you can ask through a user gate.
- looper_task_concurrency: how many of this task's Workers or Reviewers run
  at once. Lower it when steps that run at the same time would get in each
  other's way (one build, one database, one port) or when the requirement or
  the user asks; raise it only when independent steps wait for room. It
  applies at once, and the user is told.
Give "reason" with every change: the task page shows it.
"""

# How the Planner uses its advisor initialization tool: after ``TOOLS_GUIDE``, only while the project's advisor is on
# and this task's advisor profile state is ``pending``.
ADVISOR_INIT_GUIDE = """\
This task's project has the advisor enabled and needs an advisor profile initialized before planning finishes:
- looper_task_advisor_init: call with {} first to read the compatible advisor profiles (with per-million-token
  prices; null means unknown, not free), per-consult and task budgets, the judge profile (deducted first from the
  same consult budget; at least $0.10 must remain), and the suggested default. Then call it with "profile_id" from
  that list (or null if none fits / none_compatible) and a required "reason". If the requirement or user names a
  compatible profile on the list, choose it; otherwise pick one whose price fits the per-consult budget after the
  judge round. Never invent an id; a user choice cannot be overwritten.
Saving the plan without choosing a profile turns the advisor off for this task, and advise is refused
until you or the user pick one. The suggested default is not used unless you choose it.
"""

# How the Planner uses its role tools: after ``TOOLS_GUIDE``, in a project that lets its Planners define roles.
ROLES_GUIDE = """\
This project also lets you define roles for your steps. Define each role with
looper_task_role_set before any step of your reply names it (a step that
names a role not defined yet is refused); looper_task_roles reads them.
- When the work spans disciplines or platforms (front end, back end, Android,
  iOS, data, infra, docs, testing), define one work role per discipline with
  a short descriptive id (fe_rd, backend_rd, android_rd, ios_rd) and run each
  discipline's steps as its role. A role can also give a step a focus (a
  tester, a security review). A task of one discipline needs no role unless
  the requirement or the user asks for one, or a project template fits.
- Pin what the platforms share first: one step writes the interface (routes,
  payloads, errors) to a file; every platform step depends on it, and they
  run side by side; a last step integrates them and checks them together.
- Write each role's role_prompt as a brief for an expert in its discipline:
  its expertise; the platform's conventions and quality bar (idioms,
  structure, error handling, tests); what it owns (its directories) and must
  not touch (the other roles' files); how it hands off (the interface file it
  builds against, what its report tells the others); the checks it runs
  before it reports (build, tests, lint).
- kind "work": a step's Worker runs as the role ("role" in the step). kind
  "review": the role reviews a step after the built-in Reviewer, which still
  has to pass it ("review_roles" in a step with "review": true; several
  review it one after another).
- harness (optional): only how it works and communicates; Looper adds the
  boundaries, which you neither write nor change. profile_id (optional): one
  from the profiles the project allows; without it the role runs what the built-in role
  would. items (optional): skills or MCP servers its runs load besides the
  built-in role's, from role_items in looper_task_roles.
- Setting a role again makes a new version: attempts that start afterwards
  use it, a run already started keeps its own.
- The project's role templates (your [PLAN] and [RESTART] messages list
  them; looper_task_roles gives their text): when one fits a step, define the
  role from it with "template" instead of writing one; the fields you give
  replace the template's.
- A role the user edited stands: you cannot change it. Name it as it is, or
  define another role under a new id.
"""


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _bearer(header: str | None) -> str:
    scheme, _, value = (header or "").partition(" ")
    return value.strip() if scheme.lower() == "bearer" else ""


@dataclass
class _Grant:
    """What one Planner's token is good for: its task, and whether Looper's turn runs now."""

    task_id: str
    in_turn: bool = False
    read_only: bool = False  # a memory closeout turn: list and run read tools only
    vault: VaultUsage = field(default_factory=VaultUsage)
    last_advisor_rejected: tuple[str, tuple[str, ...]] | None = None
    browser_allowed: bool | None = None
    vision: bool = False


@dataclass(frozen=True)
class PlannerCall:
    """One call of a Planner's tool: the task its token is for, its checked arguments, the platform."""

    task_id: str
    arguments: Mapping[str, Any]
    platform: Any  # service.Platform
    dashboard_url: str = ""  # where a notice links the task to


class PlannerOps:
    def __init__(self, platform: Any, *, url: str, dashboard_url: str = "",
                 tools: Sequence[Tool] | None = None) -> None:
        self._platform = platform
        self._url = url.rstrip("/")
        self._dashboard_url = dashboard_url
        self._tools = {tool.name: tool for tool in ((*TOOLS, *ROLE_TOOLS, *ADVISOR_INIT_TOOLS) if tools is None else tools)}
        self._grants: dict[str, _Grant] = {}  # a token's hash -> what it is good for
        # The tasks' agent rooms (``room.RoomService``); without them the Planner has no room tools.
        self.room: Any = None
        # The explorer tools (``ops.subagents.PlannerSubagents``); without them the Planner has none.
        self.subagents: Any = None

    def last_advisor_rejected(self, task_id: str) -> tuple[str, tuple[str, ...]] | None:
        """Last rejected ``(wanted_profile, reasons)`` from ``looper_task_advisor_init`` for ``task_id``, or None."""
        for grant in self._grants.values():
            if grant.task_id == task_id:
                return grant.last_advisor_rejected
        return None

    # --- Tokens ---

    def issue(self, task_id: str) -> str:
        """A new token for ``task_id``'s Planner; the task's earlier one stops working."""
        self._drop(task_id)
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        self._grants[_digest(token)] = _Grant(task_id)
        return token

    def revoke(self, token: str) -> None:
        """``token`` stops working (its Planner stopped); a newer token of the same task keeps working."""
        self._grants.pop(_digest(token), None)

    def _drop(self, task_id: str) -> None:
        for digest in [d for d, grant in self._grants.items() if grant.task_id == task_id]:
            del self._grants[digest]

    @staticmethod
    def claims(header: str | None) -> bool:
        """Whether an ``Authorization`` header carries a Planner's token, working or not."""
        return _bearer(header).startswith(TOKEN_PREFIX)

    def _grant(self, header: str | None) -> _Grant | None:
        token = _bearer(header)
        return self._grants.get(_digest(token)) if token.startswith(TOKEN_PREFIX) else None

    def authorized(self, header: str | None) -> bool:
        """Whether the header carries a Planner's token that works."""
        return self._grant(header) is not None

    def revoke_task(self, task_id: str) -> None:
        """Every token of ``task_id``'s Planner stops working: its task is about to end."""
        from . import optional_capabilities

        self._drop(task_id)
        optional_capabilities.schedule_close_browser_session(f"planner:{task_id}")

    def set_browser_access(self, token: str, *, allowed: bool, vision: bool = False) -> None:
        """Record whether the Planner runtime holding ``token`` may use browser tools and vision."""
        if (grant := self._grants.get(_digest(token))) is not None:
            grant.browser_allowed = allowed
            grant.vision = vision

    async def _task_open(self, task_id: str) -> bool:
        """Whether ``task_id`` has not ended, read now. An ended (or deleted) task's tokens stop working here,
        whatever order its ending ran in."""
        task = await db_tasks.get_task(task_id)
        if task is not None and task["status"] in EDITABLE_STATUSES:
            return True
        self._drop(task_id)
        return False

    async def works(self, header: str | None) -> bool:
        """Whether the header carries a Planner's token that works and whose task has not ended."""
        grant = self._grant(header)
        return grant is not None and await self._task_open(grant.task_id)

    # --- The Planner's turns ---

    def begin_turn(self, token: str, *, read_only: bool | None = None) -> None:
        """The Planner holding ``token`` runs a turn Looper sent it: its calls may change things.

        ``read_only`` true keeps the turn from writing. None leaves a flag already set, so opening the turn does
        not clear a memory closeout that was marked before the model ran.
        """
        if (grant := self._grants.get(_digest(token))) is not None:
            grant.in_turn = True
            if read_only is not None:
                grant.read_only = read_only

    def end_turn(self, token: str) -> None:
        if (grant := self._grants.get(_digest(token))) is not None:
            grant.in_turn = False
            grant.read_only = False

    def set_read_only(self, token: str, read_only: bool) -> None:
        """Mark ``token`` read-only, or clear that, without opening the turn. A token that is gone is ignored."""
        if (grant := self._grants.get(_digest(token))) is not None:
            grant.read_only = read_only

    def _risk(self, name: str) -> Risk | None:
        if (tool := self._tools.get(name)) is not None:
            return tool.risk
        for catalog in (vault_ops.TOOLS, room_tools_for(MemberKind.PLANNER), subagent_ops.TOOLS):
            for tool in catalog:
                if tool.name == name:
                    return tool.risk
        return None

    @staticmethod
    def _shown(grant: _Grant | None, tools: Sequence[Tool], *, researching: bool = False) -> list[dict[str, Any]]:
        if researching or (grant is not None and grant.read_only):
            tools = [tool for tool in tools if tool.risk is Risk.READ]
        return [tool.listing() for tool in tools]

    # --- The endpoint ---

    async def listing(self, header: str | None = None) -> list[dict[str, Any]]:
        """The tools of the Planner whose token ``header`` carries: the role tools only where its project lets it
        define roles, and ``looper_task_advisor_init`` only while the project's advisor is on and the task's advisor
        profile state is ``pending``."""
        grant = self._grant(header)
        researching = grant is not None and await _research_task(grant.task_id)
        roles_on = grant is not None and await _roles_on(grant.task_id)
        advisor_init_on = grant is not None and await _advisor_init_on(grant.task_id)
        tools = self._shown(grant, [tool for tool in self._tools.values()
                                    if (roles_on or tool.name not in _ROLE_TOOL_NAMES)
                                    and (advisor_init_on or tool.name not in _ADVISOR_INIT_TOOL_NAMES)],
                            researching=researching)
        if grant is not None and self.room is not None and await self.room.enabled(grant.task_id):
            tools += self._shown(grant, room_tools_for(MemberKind.PLANNER), researching=researching)
        if grant is not None:
            config, _ = await vault.for_task(grant.task_id)
            if config is not None:
                tools += self._shown(grant, vault_ops.tools_for(config), researching=researching)
            if self.subagents is not None and await _subagents_on(grant.task_id):
                tools += self._shown(grant, subagent_ops.TOOLS, researching=researching)
            from . import optional_capabilities

            if (
                grant.browser_allowed is not False
                and optional_capabilities.browser_v1_enabled()
                and await optional_capabilities.task_browser_allowed(grant.task_id)
            ):
                tools += [tool.listing() for tool in optional_capabilities.task_browser_tools_for("planner")]
        return tools

    async def retry_safety(self, header: str | None) -> dict[str, str] | None:
        """How the MCP bridge may repeat the explorer tools (with a call id, a spawn is idempotent); None without them."""
        grant = self._grant(header)
        if grant is None or self.subagents is None or not await _subagents_on(grant.task_id):
            return None
        return {tool.name: subagent_ops.RETRY_SAFETY[tool.name].value for tool in subagent_ops.TOOLS}

    async def call(self, header: str | None, name: str, raw: Any, *, call_id: str | None = None) -> dict[str, Any]:
        """Run one tool call of the Planner whose token ``header`` carries; the protocol's answer. ``call_id`` is the
        runtime's own id of the call, which makes a repeated spawn return the first one."""
        grant = self._grant(header)
        if grant is None:
            return _error(ErrorCode.FORBIDDEN, "this Planner's token no longer works: its task ended or a new "
                                               "Planner took over")
        task_id = grant.task_id
        if not await self._task_open(task_id):  # every tool, the room's, the vault's and the explorers' included
            return _error(ErrorCode.FORBIDDEN, f"task {task_id} has ended: its Planner's tools no longer work")
        if await _research_task(task_id) and (risk := self._risk(name)) is not None and risk is not Risk.READ:
            from .. import research

            return _error(ErrorCode.FORBIDDEN, research.WRITE_REFUSAL)
        if grant.read_only and (risk := self._risk(name)) is not None and risk is not Risk.READ:
            return _error(ErrorCode.FORBIDDEN, "this turn proposes memories for the operator to confirm; it does "
                                               "not write")
        if name in ROOM_TOOL_NAMES and self.room is not None:
            return await self._room_call(grant, name, raw)
        if name in VAULT_TOOL_NAMES:
            return await self._vault_call(grant, name, raw)
        if name in subagent_ops.TOOL_NAMES and self.subagents is not None:
            return await self._subagent_call(grant, name, raw, call_id)
        from . import optional_capabilities

        if optional_capabilities.is_browser_tool(name):
            if grant.browser_allowed is False:
                return _error(
                    ErrorCode.FORBIDDEN,
                    "This Planner runtime does not support browser path-deny isolation.",
                )
            try:
                runtime_root = getattr(self._platform, "runtime_root", None)
                result = await optional_capabilities.run_task_browser_tool(
                    task_id=task_id,
                    owner_key=f"planner:{task_id}",
                    role="planner",
                    name=name,
                    raw_arguments=raw,
                    read_only=True,
                    supports_vision=grant.vision,
                    runtime_root=runtime_root,
                )
            except OpError as exc:
                return _error(exc.code, str(exc))
            except Exception as exc:
                logger.exception("task %s: the Planner's call of %s failed", task_id, name)
                return _error(ErrorCode.UNAVAILABLE, f"Looper could not do it now ({type(exc).__name__}: {exc}); try "
                                                     "again later")
            return {"status": "ok", "result": json.loads(json.dumps(result, ensure_ascii=False, default=str))}
        tool = self._tools.get(name)
        if tool is None:
            manager = name in {t.name for t in MANAGER_TOOLS}
            return _error(ErrorCode.FORBIDDEN if manager else ErrorCode.INVALID,
                          f"{name} {'is a tool of the Manager' if manager else 'is not a tool'}; your tools are: "
                          f"{', '.join(tool['name'] for tool in await self.listing(header))}")
        try:
            arguments = check_arguments(tool.schema, raw)
            named = arguments.pop("task_id", None)
            if named is not None and named != task_id:
                raise OpError(ErrorCode.FORBIDDEN, f"your tools act on your own task ({task_id}) only, not on {named}")
            if tool.name in _ROLE_TOOL_NAMES and not await _roles_on(task_id):
                raise OpError(ErrorCode.FORBIDDEN, "this task's project does not let its Planner define roles "
                                                   "(planner_roles is off): its steps run as the built-in Worker "
                                                   "and Reviewer")
            if tool.risk is not Risk.READ and not grant.in_turn:
                raise OpError(ErrorCode.NEEDS_USER_TURN, "Looper changes things only in a turn it sent you, not in a "
                                                         "turn you run on your own; do it in your next turn")
            result = await tool.run(PlannerCall(task_id, arguments, self._platform, self._dashboard_url))
            if tool.name == "looper_task_advisor_init" and "profile_id" in arguments:
                grant.last_advisor_rejected = None
        except OpError as exc:
            from ..mode_selection import OutsideModelMode

            if (tool.name == "looper_task_advisor_init" and isinstance(raw, Mapping)
                    and raw.get("profile_id") is not None and exc.details):
                rejected_reasons = exc.details.get("reasons")
                if not rejected_reasons and isinstance(exc, OutsideModelMode) and exc.details.get("reason"):
                    rejected_reasons = [str(exc.details["reason"])]
                if rejected_reasons:
                    grant.last_advisor_rejected = (str(raw.get("profile_id")), tuple(rejected_reasons))
            if tool.risk is not Risk.READ:
                await _activity(task_id, f"Planner's {name} refused ({exc.code.value}): {exc}")
            answer = _error(exc.code, str(exc), None if isinstance(exc, OutsideModelMode) else exc.details)
            if isinstance(exc, OutsideModelMode):
                answer["error"].update(reason=exc.details["reason"],
                                       allowed_profile_ids=exc.details["allowed_profile_ids"])
            return answer
        except Exception as exc:
            logger.exception("task %s: the Planner's call of %s failed", task_id, name)
            return _error(ErrorCode.UNAVAILABLE, f"Looper could not do it now ({type(exc).__name__}: {exc}); try "
                                                 "again later")
        return {"status": "ok", "result": json.loads(json.dumps(result, ensure_ascii=False, default=str))}

    async def _room_call(self, grant: _Grant, name: str, raw: Any) -> dict[str, Any]:
        """A call of a room tool, as the seat ``planner`` of its token's task."""
        task_id = grant.task_id
        tool = next((t for t in room_tools_for(MemberKind.PLANNER) if t.name == name), None)
        if tool is None:
            return _error(ErrorCode.INVALID, f"{name} is not one of your room tools")
        try:
            arguments = check_arguments(tool.schema, normalize_room_arguments(raw))
            if not await self.room.enabled(task_id):
                raise OpError(ErrorCode.FORBIDDEN, "this task's project has turned its agent room off")
            if tool.risk is not Risk.READ and not grant.in_turn:
                raise OpError(ErrorCode.NEEDS_USER_TURN, "Looper changes things only in a turn it sent you, not in a "
                                                         "turn you run on your own; do it in your next turn")
            result = await run_room_tool(self.room, task_id, Seat.planner(), name, arguments)
        except OpError as exc:
            if tool.risk is not Risk.READ:
                await _activity(task_id, f"Planner's {name} refused ({exc.code.value}): {exc}")
            return _error(exc.code, str(exc))
        except Exception as exc:
            logger.exception("task %s: the Planner's call of %s failed", task_id, name)
            return _error(ErrorCode.UNAVAILABLE, f"Looper could not do it now ({type(exc).__name__}: {exc}); try "
                                                 "again later")
        return {"status": "ok", "result": json.loads(json.dumps(result, ensure_ascii=False, default=str))}

    async def _subagent_call(self, grant: _Grant, name: str, raw: Any, call_id: str | None) -> dict[str, Any]:
        """A call of an explorer tool, as the Planner of its token's task: spawn and cancel change things, so they
        run only in a turn Looper sent; the rest is the Workers' code (``PlannerSubagents``)."""
        task_id = grant.task_id
        if name != subagent_ops.WAIT and not grant.in_turn:
            await _activity(task_id, f"Planner's {name} refused ({ErrorCode.NEEDS_USER_TURN.value}): not in Looper's turn")
            return _error(ErrorCode.NEEDS_USER_TURN, "Looper changes things only in a turn it sent you, not in a "
                                                     "turn you run on your own; do it in your next turn")
        return await self.subagents.call(task_id, name, raw, call_id=call_id, in_turn=grant.in_turn)

    async def _vault_call(self, grant: _Grant, name: str, raw: Any) -> dict[str, Any]:
        """A knowledge vault call, as the Planner of its token's task."""
        task_id = grant.task_id
        tool = next(t for t in vault_ops.TOOLS if t.name == name)
        try:
            arguments = check_arguments(tool.schema, raw)
            config, why = await vault.for_task(task_id)
            if config is None:
                raise OpError(ErrorCode.FORBIDDEN, why)
            if name not in {t.name for t in vault_ops.tools_for(config)}:
                raise OpError(ErrorCode.FORBIDDEN, "the knowledge vault is read only: no folder is writable")
            if name == vault_ops.WRITE and not grant.in_turn:
                raise OpError(ErrorCode.NEEDS_USER_TURN, "Looper changes things only in a turn it sent you, not in a "
                                                         "turn you run on your own; do it in your next turn")
            result = await vault_ops.run_tool(config, name, arguments, task_id=task_id, who="planner",
                                              worker=db_tasks.planner_agent_id(task_id), usage=grant.vault)
        except OpError as exc:
            if name == vault_ops.WRITE:
                await vault_ops.note_refusal(task_id, db_tasks.planner_agent_id(task_id), "planner", name, exc)
            return _error(exc.code, str(exc))
        except Exception as exc:
            logger.exception("task %s: the Planner's call of %s failed", task_id, name)
            return _error(ErrorCode.UNAVAILABLE, f"Looper could not do it now ({type(exc).__name__}: {exc}); try "
                                                 "again later")
        return {"status": "ok", "result": json.loads(json.dumps(result, ensure_ascii=False, default=str))}

    # --- The Planner's MCP entry ---

    @property
    def guide(self) -> str:
        """How the Planner uses its tools, for its system prompt."""
        return TOOLS_GUIDE

    def guide_for(self, *, roles: bool, room: bool = False, vault: str = "", subagents: bool = False,
                  advisor_init: bool = False) -> str:
        """How the Planner uses its tools, with the role tools where its project lets it define roles, advisor
        initialization while the task is awaiting it, the room's where its project has the agent room on, followed
        by its knowledge vault guide."""
        guide = f"{TOOLS_GUIDE}\n{ROLES_GUIDE}" if roles else TOOLS_GUIDE
        if advisor_init:
            guide = f"{guide}\n{ADVISOR_INIT_GUIDE}"
        if room and self.room is not None:
            guide = f"{guide}\n{PLANNER_ROOM_GUIDE}"
        if subagents and self.subagents is not None:
            guide = f"{guide}\n{subagent_ops.PLANNER_SUBAGENTS_GUIDE}"
        return f"{guide}\n{vault}" if vault else guide

    async def library_with_server(self, library: Any, runtime_root: Path, token: str) -> Any:
        """``library`` with Looper's MCP server for the Planner holding ``token``."""
        return await library_with_server(library, runtime_root, server_config(self._url, token), who="a Planner")


def _error(code: ErrorCode, message: str, details: Mapping[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"code": code.value, "message": message}
    if details:
        payload["details"] = dict(details)
    return {"status": "error", "error": payload}


async def _activity(task_id: str, summary: str) -> None:
    try:
        await db_activity.insert_activity(task_id=task_id, worker=db_tasks.planner_agent_id(task_id), kind="phase", category=db_activity.ActivityCategory.PROGRESS,
                                          summary=clip(summary, 500))
    except Exception:
        logger.warning("task %s: could not record the Planner's tool call", task_id, exc_info=True)


async def _execution(task: Mapping[str, Any]) -> ProjectExecution:
    """The execution settings of ``task``'s project, read now."""
    project = await db_projects.get_project(task["project_id"]) if task.get("project_id") else None
    return ProjectExecution.for_task(project, task)


async def _research_task(task_id: str) -> bool:
    """Whether ``task_id`` is a research task, read now. Its platform tools then only read."""
    from .. import research

    return research.is_research(await db_tasks.get_task(task_id))


async def _roles_on(task_id: str) -> bool:
    """Whether task ``task_id``'s project lets its Planner define roles, read now."""
    task = await db_tasks.get_task(task_id)
    return task is not None and (await _execution(task)).roles_on


async def _subagents_on(task_id: str) -> bool:
    """Whether task ``task_id``'s project has platform sub-agents on, read now."""
    task = await db_tasks.get_task(task_id)
    return task is not None and (await _execution(task)).subagents_on


async def _advisor_init_on(task_id: str) -> bool:
    """Whether ``looper_task_advisor_init`` is listed for ``task_id``: project advisor on AND state is ``pending``."""
    from ..advisor_profile import AdvisorProfileState

    task = await db_tasks.get_task(task_id)
    if task is None or task.get("advisor_profile_state") != AdvisorProfileState.PENDING.value:
        return False
    return (await _execution(task)).advisor_on


async def _advisor_init(call: PlannerCall) -> dict[str, Any]:
    """Read compatible advisor profiles or initialize the task's advisor profile (``looper_task_advisor_init``)."""
    from ..advisor_profile import (
        AdvisorProfileCaller, AdvisorProfileState, planner_advisor_init_read, set_task_advisor_profile,
    )

    task = await _task(call.task_id)
    project = await db_projects.get_project(task["project_id"]) if task.get("project_id") else None
    if not ProjectExecution.from_row(project).advisor_on:
        raise OpError(ErrorCode.FORBIDDEN, "this task's project has the advisor turned off")
    if "profile_id" not in call.arguments:
        state = task.get("advisor_profile_state")
        if state == AdvisorProfileState.USER.value:
            from ...db import profile_registry as db_profiles

            row = await db_profiles.get_profile(task["advisor_profile_id"]) if task.get("advisor_profile_id") else None
            chosen = row["name"] if row else (task.get("advisor_profile_id") or "a user profile")
            raise OpError(ErrorCode.FORBIDDEN,
                          f"the user chose {chosen} for this task's advisor; their choice stands over yours",
                          details={"reason": "user_pinned"})
        if state != AdvisorProfileState.PENDING.value:
            raise OpError(ErrorCode.FORBIDDEN,
                          f"this task's advisor profile is already {state or 'legacy'} and does not await initialization",
                          details={"reason": "not_pending"})
        return await planner_advisor_init_read(task, project)
    result = await set_task_advisor_profile(
        call.task_id,
        caller=AdvisorProfileCaller.PLANNER,
        profile_id=call.arguments.get("profile_id"),
        reason=call.arguments.get("reason") or "",
    )
    if result["state"] == AdvisorProfileState.PLANNER.value:
        await _activity(call.task_id, f"Planner initialized advisor profile: {result['name']}. Reason: {result['reason']}")
    else:
        await _activity(call.task_id, f"Planner declined advisor for this task. Reason: {result['reason']}")
    return result


async def _task(task_id: str) -> dict[str, Any]:
    task = await db_tasks.get_task(task_id)
    if task is None:
        raise OpError(ErrorCode.NOT_FOUND, f"no task {task_id}")
    return task


def _reason(call: PlannerCall) -> str:
    return " ".join(str(call.arguments.get("reason") or "").split())


def _label(role: AgentType) -> str:
    return f"{role.value.capitalize()}s"


async def _journal(task_id: str, kind: JournalKind, summary: str, step_id: str = "") -> None:
    await db_plans.save(task_id, journal=[{"step_id": step_id, "kind": kind.value,
                                           "summary": clip(summary, SUMMARY_MAX_CHARS), "learnings": []}])


# --- looper_task_profiles ---


async def _profiles(call: PlannerCall) -> dict[str, Any]:
    task = await _task(call.task_id)
    project_id = task.get("project_id")
    allowed, restricted = await choosable_profiles(project_id)
    layers = index_layers(await db_layers.list_layers(project_id, task_id=call.task_id), project_id)
    chosen = await db_layers.planner_profiles(call.task_id)
    roles = {}
    for role in PLANNER_CHOICE_ROLES:
        runs = resolve(role, layers, project_id)
        user = layers.get((Layer.TASK, role), EMPTY_LAYER).profile
        mine = next((c for c in chosen if c["role"] == role.value and c["step_id"] is None), None)
        roles[role.value] = {
            "runs": {"name": runs.profile.name, "source": runs.profile_source.value},
            "user_choice": user.name if user is not None else None,
            "your_choice": mine["profile"]["name"] if mine else None,
        }
    return {
        "allowed": [allowed_profile_view(row) for row in allowed],
        "restricted": restricted,
        "roles": roles,
        "steps": [{"step": c["step_key"] or c["step_id"], "role": c["role"], "profile": c["profile"]["name"]}
                  for c in chosen if c["step_id"] is not None],
        "note": ("runs.source: task is the user's choice for this task, which yours cannot change; planner_task "
                 "(yours for the rest of the task) and planner_step (yours for one step) are yours; the others "
                 "are the settings. A step's choice wins over the rest of the task's.")
                + " A price of null means Looper does not know it, not that it is free."
                + (" The project's list restricts the choice to the profiles listed." if restricted else
                   " The project does not restrict the choice: any profile listed here can run the role."),
    }


# --- looper_task_profile_set ---


async def _step(task_id: str, label: str) -> dict[str, Any]:
    """The task's step ``label`` (its id in the plan, or Looper's id of it) that has not ended."""
    steps = await db_steps.list_steps(task_id)
    named = [s for s in steps if label in (s.get("step_key"), s["id"])]
    step = next((s for s in named if s["status"] != "skipped"), named[0] if named else None)
    if step is None:
        open_steps = [s.get("step_key") or s["id"] for s in steps if s["status"] not in _ENDED_STEPS]
        raise OpError(ErrorCode.INVALID, f"no step {label!r} in this task's plan; the steps not done are: "
                                         f"{', '.join(open_steps) or 'none'}")
    if step["status"] in _ENDED_STEPS:
        raise OpError(ErrorCode.INVALID, f"step {label} has ended ({step['status']}): choose for a step that has not")
    return step


def _match(allowed: Sequence[Mapping[str, Any]], wanted: str) -> Mapping[str, Any] | None:
    return next((p for p in allowed if p["id"] == wanted), None) or next(
        (p for p in allowed if str(p["name"]).casefold() == wanted.strip().casefold()), None)


async def _profile_set(call: PlannerCall) -> dict[str, Any]:
    from ..profile_registry import RegistryError, check_selection

    arguments = call.arguments
    role = AgentType(arguments["role"])
    if "profile_id" not in arguments:
        raise OpError(ErrorCode.INVALID, "profile_id is required: an allowed profile's id or name, or null to clear "
                                         "your choice")
    task = await _task(call.task_id)
    project_id = task.get("project_id")
    allowed, restricted = await choosable_profiles(project_id)
    step = await _step(call.task_id, arguments["step"]) if arguments.get("step") else None
    where = f"step {step.get('step_key') or step['id']}" if step else "the rest of the task"
    wanted = arguments.get("profile_id")
    from ..acp_guards import refuse_profile

    try:
        await refuse_profile(wanted, "looper_task_profile_set")
    except RegistryError as exc:
        raise OpError(ErrorCode.FORBIDDEN, str(exc)) from None
    profile: Mapping[str, Any] | None = None
    if wanted is not None:
        profile = _match(allowed, wanted)
        if profile is None:
            raise OpError(ErrorCode.FORBIDDEN, f"{wanted!r} is {NOT_ALLOWED[restricted]}; "
                                               f"you may choose: {', '.join(p['name'] for p in allowed) or 'none'}")
        from ..mode_selection import ChoiceSource, check_choice

        await check_choice(role.value, profile["id"], ChoiceSource.PLANNER, task_id=call.task_id)
        try:
            await check_selection(profile["id"], [role.value])
            if role is AgentType.WORKER:
                # A plugin profile cannot run this task's Worker while its project's agent room is on.
                from ..profile_registry import check_plugin_room

                project = await db_projects.get_project(project_id) if project_id else None
                await check_plugin_room(profile["id"], ProjectExecution.from_row(project).room_on)
        except RegistryError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
    step_id = step["id"] if step else None
    task_roles: list[dict[str, Any] | None] = [None]
    if step:
        keys = [step["role_key"]] if step.get("role_key") else []
        if role is AgentType.REVIEWER:
            keys += review_role_keys(step)
        for key in keys:
            # New attempts load the latest definition, including each role in a work step's review chain.
            defined = await db_roles.get(call.task_id, key)
            if defined is not None and RoleKind(defined["kind"]).agent is role:
                task_roles.append(defined)
    choice = (Layer.PLANNER_STEP if step else Layer.PLANNER_TASK, role)
    for task_role in task_roles:
        layers = index_layers(await db_layers.list_layers(project_id, task_id=call.task_id, step_id=step_id,
                                                          task_role=(task_role["role_key"], task_role["version"])
                                                          if task_role else None), project_id)
        if profile is None:
            layers.pop(choice, None)
        else:
            layers[choice] = LayerValues.from_row({"profile": profile})
        runs = resolve(role, layers, project_id)
        if runs.profile_source in (Layer.TASK_ROLE, Layer.TASK):
            guidance = ("The operator can change the profile in the dashboard "
                        "(task → Roles), or you can ask through a user gate.")
            if runs.profile_source is Layer.TASK:
                owner = (f"the user chose {runs.profile.name} for this task's {_label(role)}; "
                         "their choice stands over yours")
            else:
                assert task_role is not None
                origin = {Via.PLANNER: "Planner", Via.WORKFLOW: "workflow", Via.TEMPLATE: "task template",
                          Via.USER: "user edit"}[Via(task_role["via"])]
                owner = f"the task role {task_role['role_key']} ({origin}) pins {runs.profile.name}"
                if task_role["via"] == Via.PLANNER.value and await _roles_on(call.task_id):
                    guidance = (f"Define a new version of {task_role['role_key']} with looper_task_role_set "
                                "and profile_id to change its profile.")
            raise OpError(ErrorCode.FORBIDDEN, f"{owner} ({runs.profile_source.value} layer). Nothing changed. "
                                               f"{guidance}")
    before = next((c for c in await db_layers.planner_profiles(call.task_id)
                   if c["role"] == role.value and c["step_id"] == step_id), None)
    if profile is None and before is None:
        return {"role": role.value, "for": where, "profile": None, "changed": False,
                "note": f"you had chosen nothing for the {_label(role)} of {where}"}
    reason = _reason(call)
    summary = (f"{_label(role)} of {where}: {profile['name']}" if profile is not None
               else f"{_label(role)} of {where}: the Planner's choice ({before['profile']['name']}) cleared")
    summary += f". Reason: {reason}" if reason else ""
    entry = {"step_id": step_id or "", "kind": JournalKind.PROFILE_CHOICE.value,
             "summary": clip(summary, SUMMARY_MAX_CHARS), "learnings": []}
    try:
        await db_layers.set_planner_profile(call.task_id, role.value, step_id, profile["id"] if profile else None,
                                            entry)
    except asyncpg.ForeignKeyViolationError:
        raise OpError(ErrorCode.CONFLICT, "the step or the profile was removed meanwhile; look again") from None
    await _activity(call.task_id, f"Planner chose the Agent Profile: {summary}")
    return {"role": role.value, "for": where, "profile": profile["name"] if profile else None, "changed": True,
            "next_run": {"name": runs.profile.name, "source": runs.profile_source.value},
            "note": f"the {_label(role)}' runs that start from now on use it, a retry included; a run already "
                    "started keeps its own"}


# --- looper_task_concurrency ---


# What each role's limit counts, as the journal names it.
_COUNTED = {AgentType.WORKER: "Workers", AgentType.REVIEWER: "Reviewers"}


def _journal_summary(result: Mapping[str, Any], reason: str) -> str:
    """The changes, as the task journal shows them: "Workers at once in this task: 16 → 1. Reason: ..."."""
    changes = "; ".join(f"{_COUNTED[AgentType(c['role'])]} at once in this task: {c['before']['value']} → "
                        f"{c['after']['value']}" for c in result["changes"])
    return changes + (f". Reason: {reason}" if reason else "")


def _notice_lines(result: Mapping[str, Any]) -> list[str]:
    """Each role's change, as the user is told it."""
    return [f"- 本任务：{AgentType(c['role']).value.capitalize()}（{COUNTS[AgentType(c['role'])]}）"
            f"{shown(c['before'])} → {shown(c['after'])}" for c in result["changes"]]


async def _task_concurrency(call: PlannerCall) -> dict[str, Any]:
    limits = limits_argument(call)
    task = await _task(call.task_id)
    result = await set_task_limits(call.task_id, limits)
    # What waits checks again, the journal and the activity record the change, and the task's chat is told.
    await recheck_limits(call.platform.worker_pool)
    reason = _reason(call)
    summary = _journal_summary(result, reason)
    try:
        await _journal(call.task_id, JournalKind.CONCURRENCY_CHANGE, summary)
    except Exception:
        logger.warning("task %s: could not journal the Planner's concurrency change", call.task_id, exc_info=True)
    await _activity(call.task_id, f"Planner changed the concurrency limits: {summary}")
    told = await _notify(call, task, _notice_lines(result), reason)
    return {**result, "user_told": told,
            "note": f"{NOTE} The task's journal records it{', and the user is told in the chat' if told else ''}."}


async def _notify(call: PlannerCall, task: Mapping[str, Any], lines: list[str], reason: str) -> bool:
    """Tell the chat a Telegram or Lark task came from about the change; whether there was one to tell. A group chat
    is told the task's end, not its process (``task_notice``)."""
    channel, target = notify_channel(task.get("origin_channel_id")), NotifyTarget.from_columns(task)
    if channel is None or target is None or target.group:
        return False
    name = db_tasks.task_name(title=task.get("title"), goal_id=task.get("goal_id"),
                              requirement=task.get("requirement"), task_id=call.task_id)
    link = task_link_line(call.dashboard_url, call.task_id, channel, group=target.group)
    text = "\n".join([f"⚙️ 规划者调整了并发上限 · {clip(name, 40)}", *lines, *([f"理由：{reason}"] if reason else []),
                      *([link] if link else [])])
    try:
        await call.platform.bus.publish(MessageEnvelope.create(
            source=planner_address(call.task_id), target=channel_address(channel.value, task["origin_channel_id"]),
            message_type=MessageType.CHAT_NOTICE, payload=Notice(channel, target, text, channel_id=task["origin_channel_id"]).payload(),
            metadata={"origin_channel_id": task.get("origin_channel_id")},
        ))
    except Exception:
        logger.warning("task %s: could not tell its chat of the Planner's concurrency change", call.task_id,
                       exc_info=True)
        return False
    return True


# --- looper_task_roles and looper_task_role_set ---


def _naming(steps: Sequence[Mapping[str, Any]], key: str) -> list[str]:
    """The steps of the plan (not dropped) that name role ``key``, by their id in the plan."""
    return [s.get("step_key") or s["id"] for s in steps if s["status"] != "skipped"
            and (key == s.get("role_key") or key in review_role_keys(s))]


def _role_view(row: Mapping[str, Any], steps: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """A role's current version as the Planner reads it, with the steps that name it."""
    key = row["role_key"]
    return {
        "id": key, "kind": row["kind"], "version": row["version"],
        "profile": row["profile_name"] if row["profile_id"] and row["profile_allowed"] else None,
        **({"profile_not_allowed": row["profile_name"]} if row["profile_id"] and not row["profile_allowed"] else {}),
        "role_prompt": row["role_prompt"], "harness": row["harness"], "reason": row["reason"],
        **({"edited_by_user": True} if row.get("via") == Via.USER.value else {}),
        **({"from_task_template": True} if row.get("via") == Via.TEMPLATE.value else {}),
        **({"from_workflow": True} if row.get("via") == Via.WORKFLOW.value else {}),
        **({"template": row["template_key"]} if row.get("template_key") else {}),
        **({"items": list(row["items"])} if row.get("items") else {}),
        "steps": _naming(steps, key),
    }


def _template_view(row: Mapping[str, Any]) -> dict[str, Any]:
    """A project role template as the Planner reads it."""
    return {
        "id": row["template_key"], "kind": row["kind"], "description": row["description"],
        "profile": row["profile_name"] if row["profile_id"] and row["profile_allowed"] else None,
        "role_prompt": row["role_prompt"], "harness": row["harness"],
        **({"items": list(row["items"])} if row.get("items") else {}),
    }


async def _roles(call: PlannerCall) -> dict[str, Any]:
    task = await _task(call.task_id)
    project_id = task.get("project_id")
    allowed, _ = await choosable_profiles(project_id)
    steps = await db_steps.list_steps(call.task_id)
    users = await db_layers.profile_overrides(call.task_id)
    profiles = [allowed_profile_view(row) for row in allowed]
    return {
        "roles": [_role_view(row, steps) for row in await db_roles.current(call.task_id)],
        "templates": [_template_view(row) for row in await db_templates.list_templates(project_id)]
        if project_id else [],
        "allowed_profiles": [{"profile_id": p["profile_id"], "name": p["name"], "model": p["model"],
                              "kinds": [kind.value for kind in RoleKind if kind.agent.value in p["roles"]]}
                             for p in profiles],
        "role_text_max_chars": (await _execution(task)).role_text_limit,
        # What a role may name in items: installed for such roles, global or in the project.
        "role_items": await role_items(project_id),
        "user_choice": {role.value: users[role.value]["name"] if role.value in users else None
                        for role in PLANNER_CHOICE_ROLES},
        "note": "A role without a profile runs what the step's built-in Worker or Reviewer would. A profile the user "
                "chose for this task's Workers or Reviewers (user_choice) wins over a role's; prices are in "
                "looper_task_profiles." + ("" if profiles else " No profile can be chosen here: define roles "
                                                               "without profile_id."),
    }


async def _role_set(call: PlannerCall) -> dict[str, Any]:
    arguments = call.arguments
    task = await _task(call.task_id)
    project_id = task.get("project_id")
    execution = await _execution(task)
    template: Mapping[str, Any] | None = None
    if (wanted := arguments.get("template")) is not None:
        template = await db_templates.get_template(project_id, wanted) if project_id else None
        if template is None:
            known = [row["template_key"] for row in await db_templates.list_templates(project_id)] if project_id else []
            raise OpError(ErrorCode.INVALID, f"this project has no role template {wanted!r}; its templates: "
                                             f"{', '.join(known) or 'none'}")
        if arguments.get("kind") not in (None, template["kind"]):
            raise OpError(ErrorCode.INVALID, f"template {wanted} is a {RoleKind(template['kind']).noun}: leave kind "
                                             "out, or give its kind")
    base = template or {}
    try:
        key = role_key(arguments.get("id") or (template["template_key"] if template else None))
        kind, prompt, harness = check_definition(
            arguments.get("kind") or base.get("kind"), arguments.get("role_prompt", base.get("role_prompt")),
            arguments.get("harness", base.get("harness")), execution.role_text_limit)
    except RoleError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
    current = await db_roles.get(call.task_id, key)
    if current is not None and current.get("via") in (Via.USER.value, Via.WORKFLOW.value):
        owner = "the user edited" if current["via"] == Via.USER.value else "the workflow defines"
        raise OpError(ErrorCode.FORBIDDEN, f"{owner} role {key} (v{current['version']}); its definition "
                                           "stands: name it in steps as it is, or define another role under a new id")
    if current is not None and current.get("via") == Via.TEMPLATE.value:
        raise OpError(ErrorCode.FORBIDDEN, f"role {key} (v{current['version']}) comes from the task's template; it "
                                           "stands: name it in steps as it is, or define another role under a new id")
    if current is not None and current["kind"] != kind.value:
        raise OpError(ErrorCode.INVALID, f"{key} is a {RoleKind(current['kind']).noun}; a role keeps its kind: give "
                                         f"the {kind.noun} another id")
    profile: Mapping[str, Any] | None = None
    dropped = ""
    if (wanted_profile := arguments.get("profile_id")) is not None:
        users = await db_layers.profile_overrides(call.task_id)
        if kind.agent.value in users:
            raise OpError(ErrorCode.FORBIDDEN, f"the user chose {users[kind.agent.value]['name']} for this task's "
                                               f"{_label(kind.agent)}; their choice stands: define the role without "
                                               "profile_id")
        try:
            profile = await allowed_profile(project_id, wanted_profile, kind)
        except RoleForbidden as exc:
            raise OpError(ErrorCode.FORBIDDEN, str(exc)) from None
        except RoleError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
    elif template is not None and template["profile_id"]:
        from ..acp_guards import refuse_profile
        from ..profile_registry import RegistryError

        try:
            await refuse_profile(template["profile_id"], "looper_task_role_set template")
        except RegistryError as exc:
            raise OpError(ErrorCode.FORBIDDEN, str(exc)) from None
        # The template's profile comes with it while the project still allows it.
        if template["profile_allowed"]:
            profile = {"id": template["profile_id"], "name": template["profile_name"]}
        else:
            dropped = (f" The template's profile {template['profile_name']} is not on the project's list any more: the "
                       "role runs what the built-in role would.")
    profile_id = profile["id"] if profile is not None else None
    if profile_id is not None:
        from ..mode_selection import ChoiceSource, check_choice

        await check_choice(kind.agent.value, profile_id, ChoiceSource.ROLE, task_id=call.task_id)
    if "items" in arguments:
        try:
            items = await check_items(project_id, arguments["items"])
        except RoleForbidden as exc:
            raise OpError(ErrorCode.FORBIDDEN, str(exc)) from None
        except RoleError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
    else:
        # A template's items come with it while they are installed for roles here.
        named = list((template or {}).get("items") or ())
        available = {item["id"] for item in await role_items(project_id)} if named else set()
        items = tuple(item for item in named if item in available)
        if len(items) < len(named):
            dropped += (f" The template's items {', '.join(i for i in named if i not in available)} are not installed "
                        "for roles here any more: the role runs without them.")
    steps = await db_steps.list_steps(call.task_id)
    template_key = template["template_key"] if template else None
    if current is not None and TaskRole.from_row(current).defines(kind, prompt, harness, profile_id, items) and \
            current.get("template_key") == template_key:
        return {"id": key, "kind": kind.value, "version": current["version"], "changed": False,
                "steps": _naming(steps, key), "note": "the role already reads so: no new version" + dropped}
    reason = _reason(call)
    summary = (f"Role {key} ({kind.value}) v{(current['version'] + 1) if current else 1}"
               f"{f' from template {template_key}' if template_key else ''}: "
               f"profile {profile['name'] if profile else 'as the built-in ' + kind.agent.value.capitalize()}; "
               f"harness {'its own' if harness else 'the working style that applies'}; role prompt {len(prompt)} "
               "characters" + (f"; {len(items)} item(s) of its own" if items else "")
               + (f". Reason: {reason}" if reason else ""))
    entry = {"step_id": "", "kind": JournalKind.ROLE_DEFINED.value, "summary": clip(summary, SUMMARY_MAX_CHARS),
             "learnings": []}
    try:
        version = await db_roles.add_version(call.task_id, key, {
            "kind": kind.value, "profile_id": profile_id, "role_prompt": prompt, "harness": harness, "reason": reason,
            "via": Via.PLANNER.value, "template_key": template_key, "items": items}, entry,
            after=current["version"] if current else 0)
    except asyncpg.UniqueViolationError:
        version = None
    except asyncpg.ForeignKeyViolationError:
        raise OpError(ErrorCode.CONFLICT, "the profile was removed meanwhile; look again") from None
    if version is None:
        raise OpError(ErrorCode.CONFLICT, f"role {key} changed meanwhile; look again")
    await _activity(call.task_id, f"Planner defined role {key} v{version} ({kind.value}"
                                  f"{', from template ' + template_key if template_key else ''}"
                                  f"{', profile ' + profile['name'] if profile else ''})")
    return {"id": key, "kind": kind.value, "version": version, "changed": True, "steps": _naming(steps, key),
            **({"template": template_key} if template_key else {}),
            "note": "attempts that start from now on run this version; a run already started keeps its own. Name "
                    f"it in a step's {'role' if kind is RoleKind.WORK else 'review_roles'}." + dropped}


_TASK_ID = {"type": "string", "minLength": 1, "description": "Your task's id; leave it out. Another task's is refused."}
_REASON = {"type": "string", "maxLength": REASON_MAX_CHARS,
           "description": "Why, in a sentence; the task page shows it."}
_ROLE = {"type": "string", "enum": [role.value for role in PLANNER_CHOICE_ROLES],
         "description": "worker or reviewer; never the Planner's own profile."}
_LIMIT = {"type": "integer", "minimum": 1, "maximum": CONCURRENCY_MAX}


def _limits(names: str, roles: Sequence[AgentType]) -> dict[str, Any]:
    return {"type": "object", "properties": {role.value: _LIMIT for role in roles},
            "description": f"The new limit of each role to change ({names}), from 1 to {CONCURRENCY_MAX}; null clears "
                           "it."}

TOOLS: tuple[Tool, ...] = (
    Tool(
        name="looper_task_profiles",
        description="The Agent Profiles this task's project lets you choose for its Workers and Reviewers (their "
                    "model and price per million tokens; the project may restrict the choice to a list, else any "
                    "profile that can run the role), what each role runs now and why, and your choices per step.",
        schema={"type": "object", "additionalProperties": False, "properties": {"task_id": _TASK_ID}},
        risk=Risk.READ, run=_profiles,
    ),
    Tool(
        name="looper_task_profile_set",
        description="Choose an allowed Agent Profile from looper_task_profiles for this task's Workers or "
                    "Reviewers: for the rest of the task, or with step for each attempt of that step. profile_id "
                    "null clears your choice. Applies to new runs; next_run gives the resolved profile. Refused "
                    "when the user's task choice or a step's task role pins it. For a role you defined, with role "
                    "tools on, define a new version with looper_task_role_set and profile_id; otherwise ask "
                    "through a user gate or have the operator change the profile in the dashboard (task → Roles).",
        schema={"type": "object", "required": ["role"], "additionalProperties": False, "properties": {
            "role": _ROLE,
            "profile_id": {"type": "string", "minLength": 1,
                           "description": "An allowed profile's id or name; null clears your choice."},
            "step": {"type": "string", "minLength": 1,
                     "description": "A step of the plan that has not ended (its id in the plan); leave it out for "
                                    "the rest of the task."},
            "reason": _REASON,
            "task_id": _TASK_ID,
        }},
        risk=Risk.WRITE, run=_profile_set,
    ),
    Tool(
        name="looper_task_concurrency",
        description="Change how many of this task's Workers or Reviewers run at once; it applies at once and the "
                    "user is told. A null limit clears the task's own, so the default applies; lowering one stops "
                    "nothing that runs.",
        schema={"type": "object", "required": ["limits"], "additionalProperties": False, "properties": {
            "limits": _limits("worker, reviewer", PLANNER_CHOICE_ROLES),
            "reason": _REASON,
            "task_id": _TASK_ID,
        }},
        risk=Risk.WRITE, run=_task_concurrency,
    ),
)

# Listed and run only where the task's project lets its Planner define roles (``planner_roles`` ``on``).
ROLE_TOOLS: tuple[Tool, ...] = (
    Tool(
        name="looper_task_roles",
        description="The roles you defined for this task's steps (each one's current version), the profiles the "
                    "project lets a role run on, the longest role prompt and harness it takes, and whether the user "
                    "chose this task's Worker or Reviewer profile.",
        schema={"type": "object", "additionalProperties": False, "properties": {"task_id": _TASK_ID}},
        risk=Risk.READ, run=_roles,
    ),
    Tool(
        name="looper_task_role_set",
        description="Define a role for this task's steps, or a new version of one: kind work (a step's Worker runs "
                    "as it) or review (it reviews a step after the built-in Reviewer, which still has to pass it), "
                    "its role prompt, optionally its harness (how it works and communicates; Looper adds the "
                    "boundaries) and a profile the project allows. Give the whole definition each time, or a "
                    "project role template to copy (the fields you give replace the template's). Name the role in "
                    "a step's role or review_roles.",
        schema={"type": "object", "required": [], "additionalProperties": False,
                "properties": {
                    "id": {"type": "string", "minLength": 1, "maxLength": 32,
                           "description": "The role's id in this task: letters, digits, - _ .; with template, "
                                          "the template's id when left out."},
                    "template": {"type": "string", "minLength": 1,
                                 "description": "A project role template's id (looper_task_roles lists them) to "
                                                "copy; kind and role_prompt then come from it."},
                    "kind": {"type": "string", "enum": [kind.value for kind in RoleKind],
                             "description": "Required without template."},
                    "role_prompt": {"type": "string", "minLength": 1,
                                    "description": "What the role is responsible for and how it does it; required "
                                                   "without template."},
                    "harness": {"type": "string",
                                "description": "How it works and communicates, in place of the built-in working "
                                               "style; leave it out to keep that."},
                    "profile_id": {"type": "string", "minLength": 1,
                                   "description": "An allowed profile's id or name; leave it out for what the "
                                                  "built-in role would run."},
                    "items": {"type": "array", "items": {"type": "string", "minLength": 1}, "maxItems": ITEMS_MAX,
                              "description": "Skills or MCP servers its runs load besides the built-in role's, "
                                             "from role_items in looper_task_roles (id or name); leave it out for "
                                             "none (with template, the template's)."},
                    "reason": _REASON,
                    "task_id": _TASK_ID,
                }},
        risk=Risk.WRITE, run=_role_set,
    ),
)
_ROLE_TOOL_NAMES = frozenset(tool.name for tool in ROLE_TOOLS)

# Listed and run only while the task's project has ``advisor`` on AND the task's advisor profile is ``pending``.
ADVISOR_INIT_TOOLS: tuple[Tool, ...] = (
    Tool(
        name="looper_task_advisor_init",
        description="Initialize this task's advisor Agent Profile from the compatible profiles allowed by the project. "
                    "Call with {} first to inspect compatible profiles, per-million-token prices (null means unknown, "
                    "not free), consult budgets, the judge profile (deducted first; at least $0.10 must remain), and "
                    "the suggested default. Then call with profile_id (from the returned list, or null to decline) and "
                    "required reason. Saving the plan without choosing a profile turns the advisor off for this task; "
                    "the suggested default is not used unless you choose it. Cannot overwrite a user-chosen advisor "
                    "profile or change Planner/Worker/Reviewer.",
        schema={"type": "object", "additionalProperties": False, "properties": {
            "profile_id": {"type": ["string", "null"], "minLength": 1,
                           "description": "A compatible profile's id or name from this tool's list, or null to "
                                          "decline the advisor for this task. Omit to read the compatible list first."},
            "reason": _REASON,
            "task_id": _TASK_ID,
        }},
        risk=Risk.WRITE, run=_advisor_init,
    ),
)
_ADVISOR_INIT_TOOL_NAMES = frozenset(tool.name for tool in ADVISOR_INIT_TOOLS)
