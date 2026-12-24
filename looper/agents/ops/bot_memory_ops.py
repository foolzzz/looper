"""Platform tools for per-Bot 4-tier operational memory (looper_bot_memory_read / looper_bot_memory_write)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .. import bot_memory, bot_memory_guardrails as guardrails
from ...db import bot_memories as db_bot_memories
from . import Audience, Call, ErrorCode, OpError, RestrictedTool, RetrySafety, Risk

READ_TOOL_NAME = "looper_bot_memory_read"
WRITE_TOOL_NAME = "looper_bot_memory_write"

RETRY_SAFETY: dict[str, RetrySafety] = {
    READ_TOOL_NAME: RetrySafety.READ_ONLY,
}

REFUSAL = "Bot operational memory is available only in the operator's direct turns or authorized worker runs"

BOT_MEMORY_CONTRACT = """\
## Bot Operational Memory (looper_bot_memory_read / looper_bot_memory_write)
Each Bot owns a 4-tier operational memory (`MEMORY.md` hot index, `memory/<topic>.md` topic notes, `memory/archive.md` archive).
Use `looper_bot_memory_read` to inspect your `MEMORY.md` or topic notes before updating, and `looper_bot_memory_write` with
`expected_version` (CAS) to record durable operational facts, recurring pitfalls, or `[project:<slug>]`-tagged notes.
Never store secrets or credentials; host guardrails verify paths, provenance, and concurrent writers automatically.
"""


def contract_for(listing: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> str | None:
    names = {item.get("name") for item in listing if isinstance(item, Mapping)}
    if READ_TOOL_NAME in names or WRITE_TOOL_NAME in names:
        return BOT_MEMORY_CONTRACT
    return None


async def enabled_for_bot(bot_id: str) -> bool:
    """Return True when Bot operational memory tools should be mounted for ``bot_id``.

    Mounted when ``bot_memory.enabled`` is explicitly enabled in ``system_settings`` OR the Bot
    already has operational memory documents stored in PostgreSQL. Returns ``False`` when the
    database pool is uninitialised or empty, keeping fresh default-off Manager baselines unchanged.
    """
    from ...db import system_settings

    try:
        stored = await system_settings.get_settings(("bot_memory.enabled",))
        raw = stored.get("bot_memory.enabled")
        if isinstance(raw, str) and raw.strip().lower() in ("1", "true", "yes", "on"):
            return True
        clean = guardrails.validate_bot_id(bot_id)
        docs = await db_bot_memories.list_memories(clean)
        return bool(docs)
    except Exception:
        return False


def _session_id_of(call: Call) -> str:
    turn = getattr(call, "turn", None)
    if turn is not None:
        if getattr(turn, "session_key", None):
            return str(turn.session_key)
        if getattr(turn, "chat", None):
            return f"{getattr(turn, 'channel', 'chat')}:{turn.chat}"
    return f"bot:{call.manager_id}"


def _turn_text_of(call: Call) -> str:
    turn = getattr(call, "turn", None)
    envelope = getattr(turn, "envelope", None) if turn is not None else None
    if envelope is not None and isinstance(getattr(envelope, "payload", None), Mapping):
        return str(envelope.payload.get("text") or "")
    return ""


async def run_read(
    bot_id: str,
    arguments: Mapping[str, Any],
    *,
    runtime_root: Path | None = None,
) -> dict[str, Any]:
    doc_key = arguments.get("doc_key")
    try:
        clean_bot = guardrails.validate_bot_id(bot_id)
        if not doc_key:
            docs = await bot_memory.reconcile_bot_mirror(clean_bot, runtime_root=runtime_root)
            return {
                "bot_id": clean_bot,
                "documents": [
                    {
                        "doc_key": d["doc_key"],
                        "tier": guardrails.doc_tier(d["doc_key"]),
                        "version": d["version"],
                        "sha256": d["sha256"],
                        "chars": d["chars"],
                        "line_count": d["line_count"],
                        "updated_at": d["updated_at"],
                    }
                    for d in docs
                ],
            }
        clean_key = guardrails.validate_doc_key(str(doc_key))
        await bot_memory.reconcile_bot_mirror(clean_bot, runtime_root=runtime_root)
        doc = await db_bot_memories.get_memory(clean_bot, clean_key)
        if doc is None:
            return {
                "bot_id": clean_bot,
                "doc_key": clean_key,
                "exists": False,
                "version": 0,
                "sha256": "",
                "content": "",
            }
        return {
            "bot_id": clean_bot,
            "doc_key": clean_key,
            "exists": True,
            "tier": guardrails.doc_tier(clean_key),
            "version": doc["version"],
            "sha256": doc["sha256"],
            "content": doc["content"],
            "updated_at": doc["updated_at"],
        }
    except guardrails.BotMemoryValidationError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None


async def run_write(
    bot_id: str,
    arguments: Mapping[str, Any],
    *,
    actor: str = "bot",
    source_session: str | None = None,
    work_dir: Path | None = None,
    user_turn_text: str = "",
    runtime_root: Path | None = None,
) -> dict[str, Any]:
    try:
        clean_bot = guardrails.validate_bot_id(bot_id)
        clean_key = guardrails.validate_doc_key(str(arguments.get("doc_key") or guardrails.MEMORY_DOC))
        if clean_key == guardrails.SOUL_DOC:
            raise OpError(ErrorCode.FORBIDDEN, "SOUL.md is synthesized by the host and cannot be overwritten by an agent")
        content = arguments.get("content")
        append_line = arguments.get("append_line")
        if content is None and append_line is None:
            raise OpError(ErrorCode.INVALID, "provide content or append_line")
        if content is not None and append_line is not None:
            raise OpError(ErrorCode.INVALID, "provide either content or append_line, not both")

        expected_version = arguments.get("expected_version")
        expected_sha256 = arguments.get("expected_sha256")
        if append_line is not None:
            line_text = str(append_line).strip()
            if not line_text or "\n" in line_text:
                raise OpError(ErrorCode.INVALID, "append_line must be a single non-empty line")
            if not line_text.startswith(("-", "*")):
                line_text = f"- {line_text}"
            existing = await db_bot_memories.get_memory(clean_bot, clean_key)
            prev_text = str(existing["content"]) if existing is not None else f"# {clean_bot} Operational Memory\n"
            content_to_write = prev_text.rstrip("\n") + "\n" + line_text + "\n"
            if expected_version is None and expected_sha256 is None and existing is not None:
                expected_version = existing["version"]
        else:
            content_to_write = str(content)

        saved, guardrail_events = await bot_memory.write_bot_memory(
            clean_bot,
            clean_key,
            content_to_write,
            actor=actor,
            source_session=source_session,
            reason=str(arguments.get("reason") or "agent memory update")[:200],
            expected_version=int(expected_version) if expected_version is not None else None,
            expected_sha256=str(expected_sha256) if expected_sha256 is not None else None,
            retire_line_hashes=arguments.get("retire_line_hashes") or (),
            work_dir=work_dir,
            user_turn_text=user_turn_text,
            runtime_root=runtime_root,
        )
        return {
            "bot_id": clean_bot,
            "doc_key": clean_key,
            "version": saved["version"],
            "sha256": saved["sha256"],
            "chars": saved["chars"],
            "guardrail_events": guardrail_events,
        }
    except db_bot_memories.BotMemoryConflict as exc:
        raise OpError(ErrorCode.CONFLICT, str(exc)) from None
    except guardrails.BotMemoryValidationError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None


async def _run_manager_read(call: Call) -> dict[str, Any]:
    return await run_read(call.manager_id, call.arguments, runtime_root=call.platform.runtime_root)


async def _run_manager_write(call: Call) -> dict[str, Any]:
    return await run_write(
        call.manager_id,
        call.arguments,
        actor="bot",
        source_session=_session_id_of(call),
        user_turn_text=_turn_text_of(call),
        runtime_root=call.platform.runtime_root,
    )


READ_TOOL = RestrictedTool(
    name=READ_TOOL_NAME,
    risk=Risk.READ,
    audience=Audience.OPERATOR,
    refusal=REFUSAL,
    description=(
        "List this Bot's 4-tier operational memory files (omit doc_key) or read one file "
        "(MEMORY.md, memory/<topic>.md, memory/archive.md) along with its current version and sha256."
    ),
    schema={
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "doc_key": {"type": "string", "minLength": 1, "maxLength": 96},
        },
    },
    run=_run_manager_read,
)

WRITE_TOOL = RestrictedTool(
    name=WRITE_TOOL_NAME,
    risk=Risk.WRITE,
    audience=Audience.OPERATOR,
    refusal=REFUSAL,
    description=(
        "Update this Bot's operational memory (MEMORY.md or memory/<topic>.md). Pass expected_version or "
        "expected_sha256 when replacing content, or pass append_line to append one durable fact. "
        "Host guardrails enforce secret blocking, provenance tagging, path verification, and anti-resurrection."
    ),
    schema={
        "type": "object",
        "additionalProperties": False,
        "required": ["doc_key", "reason"],
        "properties": {
            "doc_key": {"type": "string", "minLength": 1, "maxLength": 96},
            "content": {"type": "string"},
            "append_line": {"type": "string", "minLength": 1, "maxLength": 500},
            "expected_version": {"type": ["integer", "null"], "minimum": 0},
            "expected_sha256": {"type": ["string", "null"]},
            "reason": {"type": "string", "minLength": 1, "maxLength": 200},
            "retire_line_hashes": {"type": "array", "items": {"type": "string", "minLength": 4, "maxLength": 32}},
        },
    },
    run=_run_manager_write,
)

TOOLS: tuple[RestrictedTool, ...] = (READ_TOOL, WRITE_TOOL)
TOOL_NAMES = frozenset(t.name for t in TOOLS)
