"""The agent room's tools: what a step's run (``RoomOps``) and a task's Planner (``ops.planner``) call.

A Worker's or Reviewer's run in a project with the agent room or knowledge vault on gets a token
of its own when it starts (``issue``, ``run.`` and 43 random characters, kept
as a hash, never logged), naming its task and its seat; its MCP entry carries
it as the Planner's does (``looper mcp-server`` with ``LOOPER_AGENT_URL`` and
``LOOPER_AGENT_TOKEN``). The token stops working when the run ends
(``revoke_run``), and the MCP configuration files that carry it are deleted
then. The endpoint (``/api/agent/v1/``) tells a run's token by its prefix.

- **Scope.** A call acts on its token's task, as its token's seat: the sender
  of what it posts is the seat, never an argument. Who may post what to whom is
  ``room.check_scope``.
- **Tools.** A work seat has all five; a review seat has no
  ``looper_room_watch``; a task's Planner has the same four as a Reviewer's
  (it is woken for what is for it) through its own token, where its project
  has the room on. The token also carries the knowledge vault's tools where
  its project has the vault on and the setting holds (``ops.vault``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from .. import vault
from ..vault import VaultConfig
from . import vault as vault_ops
from . import subagents as subagent_ops
from .vault import TOOL_NAMES as VAULT_TOOL_NAMES, VaultUsage
from ..room import POSTABLE, MemberKind, MessageKind, RoomInput, RoomService, Seat
from . import ErrorCode, OpError, RetrySafety, Risk, Tool, check_arguments, optional_capabilities
from .service import http_mcp_enabled, http_server_config, library_with_server, server_config

logger = logging.getLogger(__name__)

# How a run's token starts ('.' is in no Manager token; 'planner.' is a Planner's).
TOKEN_PREFIX = "run."

ROSTER, POST, INBOX, READ, WATCH = ("looper_room_roster", "looper_room_post", "looper_room_inbox", "looper_room_read",
                                    "looper_room_watch")

# Keep retry metadata outside Tool declarations so installed upgrade probes can read them.
RETRY_SAFETY: dict[str, RetrySafety] = {
    ROSTER: RetrySafety.READ_ONLY,
    INBOX: RetrySafety.READ_ONLY_IF_PEEK,
    READ: RetrySafety.READ_ONLY,
}


async def _never(call: Any) -> dict[str, Any]:
    raise AssertionError("room tools run through run_tool")


_NAMES = {"type": "array", "items": {"type": "string"}, "description": 'Seats (backend_rd@s2), roles (fe_rd) or "planner"; ["all"] is everyone.'}
TOOLS: tuple[Tool, ...] = (
    Tool(
        name=ROSTER,
        description="Who is in this task's room: each seat (role@step), its step and whether it is online, waiting, "
                    "offline or not started yet; which seat you are; your unread counts.",
        schema={"type": "object", "additionalProperties": False, "properties": {}},
        risk=Risk.READ, run=_never,
    ),
    Tool(
        name=POST,
        description="Post a short message to this task's room. kind: question (you need an answer from whoever "
                    "decides it), answer (with reply_to, the question's id), interface (something others build "
                    "against is set or changed: an API, a schema, a field, a port; point to files or commits), "
                    "announce (a status others need), info. Pass resolved=true when a thread is aligned/settled "
                    "so idle peers are not woken for a closing acknowledgement. Most steps need no message.",
        schema={"type": "object", "required": ["kind", "body"], "additionalProperties": False, "properties": {
            "to": {**_NAMES, "description": _NAMES["description"] + " An answer without it goes to the asker."},
            "kind": {"type": "string", "enum": [k.value for k in POSTABLE]},
            "body": {"type": "string", "minLength": 1},
            "reply_to": {"type": "integer", "minimum": 1, "description": "The id of the message this replies to."},
            "files": {"type": "array", "items": {"type": "string"}, "description": "Paths, relative to your working directory."},
            "commits": {"type": "array", "items": {"type": "string"}, "description": "Commit ids (others read them with git show)."},
            "resolved": {"type": "boolean", "description": "Set true when the thread or concern is settled so idle peers are not woken."},
        }},
        risk=Risk.WRITE, run=_never,
    ),
    Tool(
        name=INBOX,
        description="Your unread room messages, oldest first (for_you: addressed to you); reading marks them read. "
                    "Every room tool's answer carries your unread counts. "
                    "wait_seconds: when nothing is for you yet, wait up to that long for a message for you or an "
                    "interface post; use it only when you cannot go on without one, not as a timer "
                    "(each call costs a request).",
        schema={"type": "object", "additionalProperties": False, "properties": {
            "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 120},
            "peek": {"type": "boolean", "description": "Read without marking them read."},
        }},
        risk=Risk.READ, run=_never,
    ),
    Tool(
        name=READ,
        description="Earlier room messages you can see, newest first, marking nothing read: by kind, from (a seat "
                    "or role), about (a message id: its whole thread), unanswered questions, before (a message id).",
        schema={"type": "object", "additionalProperties": False, "properties": {
            "kind": {"type": "string", "enum": [k.value for k in (MessageKind.INFO, MessageKind.QUESTION, MessageKind.ANSWER,
                                                      MessageKind.INTERFACE, MessageKind.ANNOUNCE, MessageKind.NOTICE,
                                                      MessageKind.ESCALATION)]},
            "from": {"type": "string"},
            "about": {"type": "integer", "minimum": 1},
            "unanswered": {"type": "boolean"},
            "before": {"type": "integer", "minimum": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        }},
        risk=Risk.READ, run=_never,
    ),
    Tool(
        name=WATCH,
        description="Be told in your inbox (and reminded) when a seat or role comes online or goes offline "
                    "(presence, state), or when an interface or announce message arrives (kind, optionally from). "
                    "until: first (default) or run_end.",
        schema={"type": "object", "additionalProperties": False, "properties": {
            "presence": {"type": "string"},
            "state": {"type": "string", "enum": ["online", "offline"]},
            "kind": {"type": "string", "enum": [MessageKind.INTERFACE.value, MessageKind.ANNOUNCE.value]},
            "from": {"type": "string"},
            "until": {"type": "string", "enum": ["first", "run_end"]},
        }},
        risk=Risk.WRITE, run=_never,
    ),
)
TOOL_NAMES = frozenset(tool.name for tool in TOOLS)
_BY_NAME = {tool.name: tool for tool in TOOLS}


def tools_for(kind: MemberKind) -> tuple[Tool, ...]:
    """The room tools a member of ``kind`` has."""
    if kind is MemberKind.WORK:
        return TOOLS
    return tuple(tool for tool in TOOLS if tool.name != WATCH)


def normalize_room_arguments(raw: Any) -> Any:
    """A call's arguments with the forms models write taken as meant: ``"to": "all"`` (or one name) as a list."""
    if isinstance(raw, dict) and isinstance(raw.get("to"), str):
        return {**raw, "to": [raw["to"]]}
    return raw


async def run_tool(room: RoomService, task_id: str, seat: Seat, name: str, arguments: Mapping[str, Any], *,
                   mode: RoomInput = RoomInput.PULL) -> dict[str, Any]:
    """Run room tool ``name`` with its checked ``arguments`` for ``seat`` in ``task_id``'s room."""
    if name == ROSTER:
        return await room.roster(task_id, seat)
    if name == POST:
        extra = {"resolved": bool(arguments["resolved"])} if "resolved" in arguments else {}
        return await room.post(task_id, seat, kind=arguments["kind"], body=arguments["body"],
                               to=arguments.get("to"), reply_to=arguments.get("reply_to"),
                               files=arguments.get("files") or (), commits=arguments.get("commits") or (), mode=mode,
                               **extra)
    if name == INBOX:
        return await room.inbox(task_id, seat, wait_seconds=int(arguments.get("wait_seconds") or 0),
                                peek=bool(arguments.get("peek")))
    if name == READ:
        return await room.read(task_id, seat, kind=arguments.get("kind"), sender=arguments.get("from"),
                               about=arguments.get("about"), unanswered=bool(arguments.get("unanswered")),
                               before=arguments.get("before"), limit=int(arguments.get("limit") or 20))
    if name == WATCH:
        return await room.watch(task_id, seat, presence=arguments.get("presence"), state=arguments.get("state"),
                                kind=arguments.get("kind"), sender=arguments.get("from"),
                                until=arguments.get("until") or "first", mode=mode)
    raise OpError(ErrorCode.INVALID, f"no room tool {name!r}")


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _bearer(header: str | None) -> str:
    scheme, _, value = (header or "").partition(" ")
    return value.strip() if scheme.lower() == "bearer" else ""


def validate_grant(record: Any, *, run_id: str, task_id: str) -> None:
    """Reject damaged grants and grants belonging to another run before startup imports them."""
    if not isinstance(record, dict) or type(record.get("format")) is not int or record["format"] != 1:
        raise ValueError("unsupported run grant format")
    digest = record.get("digest")
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-fA-F]{64}", digest) is None:
        raise ValueError("invalid run grant digest")
    if not isinstance(record.get("task_id"), str) or not record["task_id"] or record["task_id"] != task_id:
        raise ValueError("run grant task does not match")
    seat = record.get("seat")
    if not isinstance(seat, dict) or seat.keys() != Seat.__dataclass_fields__.keys():
        raise ValueError("invalid run grant seat fields")
    if any(not isinstance(seat[key], str) or not seat[key] for key in ("key", "role", "kind", "run")):
        raise ValueError("invalid run grant seat")
    if seat["run"] != run_id:
        raise ValueError("run grant run does not match")
    if any(seat[key] is not None and not isinstance(seat[key], str)
           for key in ("step_id", "step_key", "work_dir")):
        raise ValueError("invalid run grant seat details")
    try:
        MemberKind(seat["kind"])
    except ValueError as exc:
        raise ValueError("invalid run grant seat kind") from exc
    if type(record.get("room")) is not bool:
        raise ValueError("invalid run grant room flag")
    if "subagents" in record and type(record["subagents"]) is not bool:
        raise ValueError("invalid run grant subagents flag")
    if "browser" in record and type(record["browser"]) is not bool:
        raise ValueError("invalid run grant browser flag")
    if "vision" in record and type(record["vision"]) is not bool:
        raise ValueError("invalid run grant vision flag")
    try:
        RoomInput(record.get("mode", RoomInput.PULL))
    except (ValueError, TypeError) as exc:
        raise ValueError("invalid run grant room input mode") from exc
    for key in ("vault_tools", "mcp_files"):
        if not isinstance(record.get(key), list) or any(not isinstance(value, str) for value in record[key]):
            raise ValueError(f"invalid run grant {key}")


class GrantState(StrEnum):
    ACTIVE = "active"
    PENDING_ADOPTION = "pending_adoption"


@dataclass
class _Grant:
    task_id: str
    seat: Seat
    room: bool = True
    mode: RoomInput = RoomInput.PULL
    vault_tools: tuple[Tool, ...] = ()
    usage: VaultUsage = field(default_factory=VaultUsage)
    state: GrantState = GrantState.ACTIVE
    kept: bool = False
    subagents: bool = False
    browser: bool = False
    vision: bool = False
    live_worker: bool = False
    manager_id: str | None = None


class RoomOps:
    def __init__(self, room: RoomService, *, url: str, runtime_root: Path | None = None) -> None:
        self.room = room
        self._url = url.rstrip("/")
        self._runtime_root = runtime_root
        self._grants: dict[str, _Grant] = {}  # a token's hash -> what it is good for
        self._files: dict[str, set[str]] = {}  # a run -> the MCP configuration files that carry its token
        self.subagents: subagent_ops.WorkerSubagents | None = None
        self.live_workers: Any = None
        # A run whose calls the outbound review's hook checks -> where its reviews run, the files it wrote last, and
        # whether the operator was told of a block (once a run).
        self._reviews: dict[str, tuple[Path, str, Any]] = {}
        self._writes: dict[str, list[Any]] = {}
        self._notified: set[str] = set()

    # --- Tokens ---

    def issue(self, task_id: str, seat: Seat, *, room: bool = True, vault: VaultConfig | None = None,
              kept: bool = False, mode: RoomInput = RoomInput.PULL, subagents: bool = False,
              browser: bool = False, vision: bool = False, live_worker: bool = False,
              manager_id: str | None = None) -> str:
        """A new token for ``seat``'s run in ``task_id``."""
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        self._grants[_digest(token)] = _Grant(task_id, seat, room=room, kept=kept, mode=mode,
                                               subagents=subagents and seat.kind is MemberKind.WORK,
                                               vault_tools=vault_ops.tools_for(vault) if vault else (),
                                               browser=browser, vision=vision, live_worker=live_worker,
                                               manager_id=manager_id)
        return token

    def revoke_run(self, run: str) -> None:
        """``run`` ended: its tokens stop working and the files that carry them go."""
        for digest in [d for d, grant in self._grants.items() if grant.seat.run == run]:
            del self._grants[digest]
        self._reviews.pop(run, None)
        self._writes.pop(run, None)
        self._notified.discard(run)
        for path in self._files.pop(run, set()):
            Path(path).unlink(missing_ok=True)
        optional_capabilities.schedule_close_browser_session(f"run:{run}")

    def export_run(self, run: str) -> dict | None:
        """Persist a run's grant without its bearer token, ready for a planned restart."""
        for digest, grant in self._grants.items():
            if grant.seat.run == run:
                return {"format": 1, "digest": digest, "task_id": grant.task_id,
                        "seat": asdict(grant.seat), "room": grant.room, "mode": grant.mode.value,
                        "vault_tools": [tool.name for tool in grant.vault_tools],
                        "mcp_files": sorted(self._files.get(run, ())),
                        **({"subagents": True} if grant.subagents else {}),
                        **({"browser": True} if grant.browser else {}),
                        **({"vision": True} if grant.vision else {})}
        return None

    def import_pending(self, record: dict) -> None:
        """Restore a token before HTTP listens; adoption must activate it before tools run.

        The vault's per-run written-byte counter restarts at zero on adoption.
        """
        run = record.get("seat", {}).get("run") if isinstance(record.get("seat"), dict) else None
        validate_grant(record, run_id=run, task_id=record.get("task_id"))
        seat = Seat(**{**record["seat"], "kind": MemberKind(record["seat"]["kind"])})
        grant = _Grant(record["task_id"], seat, room=record["room"], mode=RoomInput(record.get("mode", RoomInput.PULL)),
                       subagents=record.get("subagents", False) and seat.kind is MemberKind.WORK,
                       vault_tools=tuple(tool for tool in vault_ops.TOOLS if tool.name in record["vault_tools"]),
                       state=GrantState.PENDING_ADOPTION, kept=True,
                       browser=bool(record.get("browser", False)),
                       vision=bool(record.get("vision", False)))
        self._grants[record["digest"]] = grant
        self._files[seat.run] = set(record["mcp_files"])

    def activate_run(self, run: str) -> None:
        for grant in self._grants.values():
            if grant.seat.run == run and grant.state is GrantState.PENDING_ADOPTION:
                grant.state = GrantState.ACTIVE

    @staticmethod
    def claims(header: str | None) -> bool:
        """Whether an ``Authorization`` header carries a run's token, working or not."""
        return _bearer(header).startswith(TOKEN_PREFIX)

    def _grant(self, header: str | None) -> _Grant | None:
        token = _bearer(header)
        return self._grants.get(_digest(token)) if token.startswith(TOKEN_PREFIX) else None

    def authorized(self, header: str | None) -> bool:
        return self._grant(header) is not None

    def bind_subagents(self, run: str, recorder: Any, launch: Any) -> None:
        grant = next((g for g in self._grants.values() if g.seat.run == run and g.subagents), None)
        if grant is not None and self.subagents is not None:
            self.subagents.bind(grant.task_id, grant.seat, recorder, launch)

    async def end_subagents(self, run: str) -> None:
        if self.subagents is None:
            return
        # No new call can enter while the per-run admission lock drains.
        self.revoke_run(run)
        try:
            await self.subagents.end(run)
        except Exception:
            logger.exception("worker %s explorer cancellation deferred to recovery", run)

    def grant_state(self, header: str | None) -> GrantState | None:
        grant = self._grant(header)
        return grant.state if grant is not None else None

    # --- The endpoint ---

    def listing(self, header: str | None) -> list[dict[str, Any]]:
        grant = self._grant(header)
        if grant is None:
            return []
        room_tools = tools_for(grant.seat.kind) if grant.room else ()
        agent_tools = subagent_ops.TOOLS if grant.subagents else ()
        role_name = "worker" if grant.seat.kind is MemberKind.WORK else "reviewer"
        browser_tools = optional_capabilities.task_browser_tools_for(role_name) if grant.browser else ()
        live_tools: tuple[Tool, ...] = ()
        if grant.live_worker:
            from . import bot_memory_ops
            from .live_workers import WORKER_DONE_TOOL

            mem_tools: tuple[Tool, ...] = ()
            if grant.manager_id:
                mem_tools = (
                    bot_memory_ops.TOOLS
                    if grant.seat.kind is MemberKind.WORK
                    else (bot_memory_ops.READ_TOOL,)
                )
            live_tools = (WORKER_DONE_TOOL, *mem_tools)
        listed = [tool.listing() for tool in (*room_tools, *grant.vault_tools, *agent_tools, *browser_tools, *live_tools)]
        if grant.live_worker:
            for tool in listed:
                if tool["name"] == POST:
                    tool["description"] = (
                        "Post a message to this task's single room. Address teammates naturally with @mention in body "
                        "(@seat, @role, @lead, @all) or via `to` (optional when body @mentions someone). "
                        "kind: question, answer (reply_to auto-binds if omitted), interface, announce, info. "
                        "Set resolved=true when your reply settles the peer thread."
                    )
                    tool["inputSchema"]["properties"] = {
                        **tool["inputSchema"]["properties"],
                        "resolved": {
                            "type": "boolean",
                            "description": "Set true when this message resolves the peer question or review concern.",
                        },
                    }
        if grant.mode is not RoomInput.PULL:
            for tool in listed:
                if tool["name"] == INBOX:
                    if grant.mode is RoomInput.PUSHED_WAITS:
                        tool["description"] = ("Your unread room messages, oldest first; reading marks them read. "
                                               "Every room tool's answer carries your unread counts. "
                                               "Messages are delivered to you. "
                                               "Use this inbox only when a delivery says more are waiting. "
                                               "To wait for an answer, use a waiting report.")
                        tool["inputSchema"]["properties"] = {
                            key: value for key, value in tool["inputSchema"]["properties"].items()
                            if key != "wait_seconds"}
                    else:
                        tool["description"] += (" Messages are delivered to you. "
                                                "A wait returns at once when a delivery arrives; read it in your run.")
                elif tool["name"] == WATCH:
                    tool["description"] = ("Have a notice delivered to your run when a seat or role comes online "
                                           "or goes offline (presence, state), or when an interface or announce "
                                           "message arrives (kind, optionally from). "
                                           "until: first (default) or run_end.")
        return listed

    def retry_safety(self, header: str | None) -> dict[str, str] | None:
        grant = self._grant(header)
        if grant is None or not grant.kept:
            return None
        room_tools = tools_for(grant.seat.kind) if grant.room else ()
        agent_tools = subagent_ops.TOOLS if grant.subagents else ()
        safety = {**RETRY_SAFETY, **vault_ops.RETRY_SAFETY, **subagent_ops.RETRY_SAFETY}
        return {tool.name: safety.get(tool.name, RetrySafety.NOT_RETRYABLE).value
                for tool in (*room_tools, *grant.vault_tools, *agent_tools)}

    async def call(self, header: str | None, name: str, raw: Any, *, call_id: str | None = None) -> dict[str, Any]:
        grant = self._grant(header)
        if grant is None:
            return _error(ErrorCode.FORBIDDEN, "this run's token no longer works: its run ended")
        if name in subagent_ops.TOOL_NAMES and grant.subagents:
            if grant.state is not GrantState.ACTIVE or self.subagents is None:
                return _error(ErrorCode.UNAVAILABLE, "this run's explorer tools are awaiting adoption")
            return await self.subagents.call(grant.task_id, grant.seat, name, raw, call_id=call_id)
        if optional_capabilities.is_browser_tool(name):
            if not grant.browser:
                return _error(ErrorCode.FORBIDDEN, "this run does not have managed browser access")
            if grant.state is not GrantState.ACTIVE:
                return _error(ErrorCode.UNAVAILABLE, "this run's managed browser tools are awaiting adoption")
            role_name = "worker" if grant.seat.kind is MemberKind.WORK else "reviewer"
            try:
                result = await optional_capabilities.run_task_browser_tool(
                    task_id=grant.task_id,
                    owner_key=f"run:{grant.seat.run}",
                    role=role_name,
                    name=name,
                    raw_arguments=raw,
                    read_only=grant.seat.kind is not MemberKind.WORK,
                    supports_vision=grant.vision,
                    runtime_root=self._runtime_root,
                )
            except OpError as exc:
                return _error(exc.code, str(exc))
            except Exception as exc:
                logger.exception("task %s: %s's call of %s failed", grant.task_id, grant.seat.key, name)
                return _error(ErrorCode.UNAVAILABLE, f"Looper could not do it now ({type(exc).__name__}: {exc}); go on "
                                                     "without it")
            return {"status": "ok", "result": json.loads(json.dumps(result, ensure_ascii=False, default=str))}
        if grant.live_worker and grant.manager_id and name in ("looper_bot_memory_read", "looper_bot_memory_write"):
            from . import bot_memory_ops

            if name == bot_memory_ops.WRITE_TOOL_NAME and grant.seat.kind is not MemberKind.WORK:
                return _error(ErrorCode.FORBIDDEN, "review seats have read-only access to Bot operational memory")
            tool_def = bot_memory_ops.READ_TOOL if name == bot_memory_ops.READ_TOOL_NAME else bot_memory_ops.WRITE_TOOL
            try:
                arguments = check_arguments(tool_def.schema, raw)
                if name == bot_memory_ops.READ_TOOL_NAME:
                    result = await bot_memory_ops.run_read(
                        grant.manager_id,
                        arguments,
                        runtime_root=self._runtime_root,
                    )
                else:
                    work_path = Path(grant.seat.work_dir) if grant.seat.work_dir else None
                    result = await bot_memory_ops.run_write(
                        grant.manager_id,
                        arguments,
                        actor="worker",
                        source_session=f"worker:{grant.seat.run}",
                        work_dir=work_path,
                        runtime_root=self._runtime_root,
                    )
            except OpError as exc:
                return _error(exc.code, str(exc))
            except Exception as exc:
                logger.exception("task %s: %s's call of %s failed", grant.task_id, grant.seat.key, name)
                return _error(ErrorCode.UNAVAILABLE, f"Looper could not do it now ({type(exc).__name__}: {exc})")
            return {"status": "ok", "result": json.loads(json.dumps(result, ensure_ascii=False, default=str))}
        if grant.live_worker and name == "looper_worker_done":
            from .live_workers import WORKER_DONE_TOOL

            if self.live_workers is None:
                return _error(ErrorCode.UNAVAILABLE, "live worker pool is unavailable")
            try:
                arguments = check_arguments(WORKER_DONE_TOOL.schema, raw)
                result = await self.live_workers.record_worker_done(
                    task_id=grant.task_id,
                    seat_key=grant.seat.key,
                    outcome=str(arguments["outcome"]),
                    summary=str(arguments["summary"]),
                    files_modified=arguments.get("files_modified") or (),
                    verdict=arguments.get("verdict"),
                    reviewed_sha=arguments.get("reviewed_sha"),
                    target_seat=arguments.get("target_seat"),
                )
            except OpError as exc:
                return _error(exc.code, str(exc))
            except Exception as exc:
                logger.exception("task %s: %s's call of %s failed", grant.task_id, grant.seat.key, name)
                return _error(ErrorCode.UNAVAILABLE, f"Looper could not do it now ({type(exc).__name__}: {exc})")
            return {"status": "ok", "result": json.loads(json.dumps(result, ensure_ascii=False, default=str))}
        room_tools = tools_for(grant.seat.kind) if grant.room else ()
        tools = {tool.name: tool for tool in (*room_tools, *grant.vault_tools)}
        tool = tools.get(name)
        if tool is None:
            return _error(ErrorCode.FORBIDDEN if name in TOOL_NAMES or name.startswith("looper_") else ErrorCode.INVALID,
                          f"{name} is not one of your tools; they are: {', '.join(tools)}")
        if name in VAULT_TOOL_NAMES:
            return await self._vault_call(grant, tool, raw)
        try:
            schema = tool.schema
            if name == POST and (grant.live_worker or (isinstance(raw, Mapping) and "resolved" in raw)):
                schema = {
                    **tool.schema,
                    "properties": {
                        **tool.schema["properties"],
                        "resolved": {"type": "boolean"},
                    },
                }
            arguments = check_arguments(schema, normalize_room_arguments(raw))
            if name == INBOX and grant.mode is RoomInput.PUSHED_WAITS and "wait_seconds" in arguments:
                raise OpError(ErrorCode.INVALID, "wait_seconds is unavailable: room messages are delivered to "
                                               "your run. If nothing else is left, use a waiting report.")
            result = await run_tool(self.room, grant.task_id, grant.seat, name, arguments, mode=grant.mode)
        except OpError as exc:
            if tool.risk is not Risk.READ:
                await _note_refusal(grant.task_id, grant.seat, name, exc)
            return _error(exc.code, str(exc))
        except Exception as exc:
            logger.exception("task %s: %s's call of %s failed", grant.task_id, grant.seat.key, name)
            return _error(ErrorCode.UNAVAILABLE, f"Looper could not do it now ({type(exc).__name__}: {exc}); go on "
                                                 "without it")
        return {"status": "ok", "result": json.loads(json.dumps(result, ensure_ascii=False, default=str))}

    async def _vault_call(self, grant: _Grant, tool: Tool, raw: Any) -> dict[str, Any]:
        """A knowledge vault call as this run's seat, checked against the current setting."""
        name = tool.name
        seat = grant.seat
        try:
            arguments = check_arguments(tool.schema, raw)
            config, why = await vault.for_task(grant.task_id)
            if config is None:
                raise OpError(ErrorCode.FORBIDDEN, why)
            if name not in {t.name for t in vault_ops.tools_for(config)}:
                raise OpError(ErrorCode.FORBIDDEN, "the knowledge vault is read only: no folder is writable")
            result = await vault_ops.run_tool(config, name, arguments, task_id=grant.task_id, who=seat.key,
                                              worker=seat.run or seat.key, usage=grant.usage)
        except OpError as exc:
            if name == vault_ops.WRITE:
                await vault_ops.note_refusal(grant.task_id, seat.run or seat.key, seat.key, name, exc)
            return _error(exc.code, str(exc))
        except Exception as exc:
            logger.exception("task %s: %s's call of %s failed", grant.task_id, seat.key, name)
            return _error(ErrorCode.UNAVAILABLE, f"Looper could not do it now ({type(exc).__name__}: {exc}); go on "
                                                 "without it")
        return {"status": "ok", "result": json.loads(json.dumps(result, ensure_ascii=False, default=str))}

    # --- A run's MCP entry ---

    # --- The outbound review's hook in a step's run of a task outside content went into (RFC section 6.3) ---

    def tool_hook(self, token: str, run: str, runtime_root: Path, claude_bin: str, library: Any = None) -> Any:
        """The PreToolUse hook (``outbound_hook.ToolHook``) for the run holding ``token``; its config goes when the
        run ends. Its reviews run under ``runtime_root`` with ``claude_bin``, and its MCP tool names stand for the
        servers ``library`` loads and the tools of its grant (``outbound_hook.Trusted``)."""
        from .. import outbound_hook

        hook = outbound_hook.write_hook(runtime_root, f"run-{run}", url=self._url, token=token)
        self._files.setdefault(run, set()).add(str(runtime_root.absolute() / ".local" / "outbound-hook" /
                                                   f"run-{run}.json"))
        grant = self._grants.get(_digest(token))
        tools = (*(tools_for(grant.seat.kind) if grant.room else ()), *grant.vault_tools) if grant else ()
        self._reviews[run] = (runtime_root, claude_bin,
                              outbound_hook.Trusted.of(library, [tool.name for tool in tools]))
        return hook

    async def check_outbound(self, header: str | None, payload: Any) -> dict[str, Any]:
        """The hook's answer for one tool call of the run holding ``header``'s token (``outbound_hook.answer``), as
        its task's: a call of a run whose token no longer works, or that goes wrong, is blocked."""
        from .. import outbound_hook

        grant = self._grant(header)
        if grant is None or grant.state is not GrantState.ACTIVE or grant.seat.run not in self._reviews:
            return {"decision": "block", "message": outbound_hook.BLOCKED_MESSAGE.format(
                reason="this run's token no longer works")}
        run, task_id = grant.seat.run, grant.task_id
        runtime_root, claude_bin, trusted = self._reviews[run]
        writes = self._writes.setdefault(run, [])

        async def place() -> Any:
            return await outbound_hook.task_placed(task_id)

        try:
            answer, review = await outbound_hook.answer(payload, agent_id=f"run-{run}", place=place,
                                                        writes=list(writes[-outbound_hook.CONTENT_TOOLS_KEPT:]),
                                                        runtime_root=runtime_root, claude_bin=claude_bin,
                                                        trusted=trusted, task_id=task_id)
        except Exception:
            logger.exception("the outbound check of a call of run %s failed", run)
            return {"decision": "block", "message": outbound_hook.BLOCKED_MESSAGE.format(
                reason="the check could not run")}
        if answer["decision"] == "allow":
            if (write := outbound_hook.write_of(payload)) is not None:
                writes.append(write)
                del writes[:-outbound_hook.CONTENT_TOOLS_KEPT]
        elif review is not None and run not in self._notified:  # once a run
            self._notified.add(run)
            data = payload if isinstance(payload, Mapping) else {}
            tool_input = data.get("tool_input") if isinstance(data.get("tool_input"), Mapping) else {}
            await outbound_hook.notify_blocked(f"run {run} of task {task_id}", str(data.get("tool_name") or ""),
                                               str(tool_input.get("command") or ""), review.reason, review.review_id)
        return answer

    async def library_with_server(self, library: Any, runtime_root: Path, token: str, run: str, *,
                                  reconnect_seconds: int | None = None, runtime_type: str | None = None,
                                  transport: str | None = None) -> Any:
        """``library`` with Looper's MCP server for the run holding ``token``; its file goes when the run ends."""
        grant = self._grants.get(_digest(token))
        who = grant.seat.key if grant is not None else "a run"
        config = (http_server_config(self._url, token)
                  if http_mcp_enabled(runtime_type, transport=transport)
                  else server_config(self._url, token, reconnect_seconds=reconnect_seconds))
        with_server = await library_with_server(library, runtime_root, config, who=who)
        if with_server.mcp_config:
            self._files.setdefault(run, set()).add(str(with_server.mcp_config))
        return with_server


def _error(code: ErrorCode, message: str) -> dict[str, Any]:
    return {"status": "error", "error": {"code": code.value, "message": message}}


async def _note_refusal(task_id: str, seat: Seat, name: str, exc: OpError) -> None:
    from ...db import activity as db_activity

    try:
        await db_activity.insert_activity(task_id=task_id, worker=seat.run or seat.key, kind="phase", category=db_activity.ActivityCategory.PROGRESS,
                                          summary=f"Room: {seat.key}'s {name} refused ({exc.code.value}): {exc}"[:500])
    except Exception:
        logger.warning("task %s: could not note a refused room call", task_id, exc_info=True)
