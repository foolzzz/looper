"""Operator-only HTTP v1 domain for per-Bot 4-tier operational memory (``/api/v1/bots/memories/*``)."""

from __future__ import annotations

from typing import Any

from ...db import bot_memories as db_bot_memories
from .. import bot_memory, bot_memory_guardrails as guardrails, bot_memory_tidy
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _OBJ, _STR, _array, _object
from ..ops import ErrorCode, PublicOpError

_NON_EMPTY = {"type": "string", "minLength": 1}
_NULL_INT: dict[str, Any] = {"type": ["integer", "null"]}

BOT_MEMORY_SUMMARY_VIEW = _object(
    {
        "bot_id": _STR,
        "doc_key": _STR,
        "tier": _STR,
        "sha256": _STR,
        "version": _INT,
        "chars": _INT,
        "line_count": _INT,
        "updated_at": _NULL_STR,
    },
    closed=True,
)

BOT_MEMORY_DOC_VIEW = _object(
    {
        "bot_id": _STR,
        "doc_key": _STR,
        "tier": _STR,
        "content": _STR,
        "sha256": _STR,
        "version": _INT,
        "chars": _INT,
        "line_count": _INT,
        "writers": _OBJ,
        "tombstones": _array(_OBJ),
        "last_write_at": _NULL_STR,
        "updated_at": _NULL_STR,
    },
    closed=True,
)

BOT_MEMORY_HISTORY_VIEW = _object(
    {
        "bot_id": _STR,
        "doc_key": _STR,
        "version": _INT,
        "batch_id": _NULL_STR,
        "prev_sha256": _STR,
        "new_sha256": _STR,
        "actor": _STR,
        "source_session": _NULL_STR,
        "reason": _STR,
        "guardrail_events": _array(_OBJ),
        "undone_at": _NULL_STR,
        "created_at": _NULL_STR,
    },
    closed=True,
)

RESULTS: dict[str, Any] = {}

OPERATIONS = (
    Operation(
        "bot_memories.list",
        "POST",
        "/api/v1/bots/memories/list",
        "List 4-tier operational memory documents for a Bot.",
        "List 4-tier operational memory documents for a Bot. Includes SOUL.md, MEMORY.md, memory/<topic>.md, memory/archive.md, and the local mirror path. Operator only.",
        _object(
            {
                "bot_id": _NON_EMPTY,
                "reconcile_mirror": _BOOL,
            },
            ["bot_id"],
            closed=True,
        ),
        _object(
            {
                "bot_id": _STR,
                "mirror_dir": _STR,
                "documents": _array(BOT_MEMORY_SUMMARY_VIEW),
            },
            closed=True,
        ),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "bot_memories.get",
        "POST",
        "/api/v1/bots/memories/get",
        "Read one Bot operational memory document and its revision history.",
        "Read one Bot operational memory document and its revision history. Creates an empty shell view if not yet written. Operator only.",
        _object(
            {
                "bot_id": _NON_EMPTY,
                "doc_key": _NON_EMPTY,
                "history_limit": {"type": "integer", "minimum": 1, "maximum": 200},
                "reconcile_mirror": _BOOL,
            },
            ["bot_id", "doc_key"],
            closed=True,
        ),
        _object(
            {
                "exists": _BOOL,
                "document": BOT_MEMORY_DOC_VIEW,
                "history": _array(BOT_MEMORY_HISTORY_VIEW),
            },
            closed=True,
        ),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "bot_memories.update",
        "POST",
        "/api/v1/bots/memories/update",
        "Update a Bot operational memory document with optimistic locking and local mirror sync.",
        "Update a Bot operational memory document with optimistic locking and local mirror sync. Records history for 1-click Undo. Operator only.",
        _object(
            {
                "bot_id": _NON_EMPTY,
                "doc_key": _NON_EMPTY,
                "content": _STR,
                "expected_version": _NULL_INT,
                "expected_sha256": _NULL_STR,
                "reason": _STR,
            },
            ["bot_id", "doc_key", "content"],
            closed=True,
        ),
        _object(
            {
                "document": BOT_MEMORY_DOC_VIEW,
                "guardrail_events": _array(_OBJ),
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "bot_memories.undo",
        "POST",
        "/api/v1/bots/memories/undo",
        "Undo a Bot memory revision or multi-doc Tidy-up batch.",
        "Undo a Bot memory revision or multi-doc Tidy-up batch. Syncs restored files to the local Markdown mirror. Operator only.",
        _object(
            {
                "bot_id": _NON_EMPTY,
                "doc_key": _NON_EMPTY,
                "target_version": {"type": "integer", "minimum": 1},
                "batch_id": _NON_EMPTY,
                "reason": _STR,
            },
            ["bot_id"],
            closed=True,
        ),
        _object(
            {
                "restored_documents": _array(BOT_MEMORY_DOC_VIEW),
                "undone_batch_id": _NULL_STR,
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "bot_memories.tidy",
        "POST",
        "/api/v1/bots/memories/tidy",
        "Preview or apply a lossless line-hash anchored Tidy-up pass for a Bot's MEMORY.md.",
        "Preview or apply a lossless line-hash anchored Tidy-up pass for a Bot's MEMORY.md. Uses the RFC 0001 no-tools model pass (dry_run defaults to true). Operator only.",
        _object(
            {
                "bot_id": _NON_EMPTY,
                "dry_run": _BOOL,
                "force": _BOOL,
            },
            ["bot_id"],
            closed=True,
        ),
        _object(
            {
                "bot_id": _STR,
                "dry_run": _BOOL,
                "applied": _BOOL,
                "batch_id": _NULL_STR,
                "actions": _array(_OBJ),
                "skipped_actions": _array(_OBJ),
                "removed_lines": _INT,
                "total_lines_before": _INT,
                "reason": _STR,
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "bot_memories.converge",
        "POST",
        "/api/v1/bots/memories/converge",
        "Converge legacy specialist memories, lessons, and scratchpad entries into Bot operational memory.",
        "Converge legacy specialist memories, lessons, and scratchpad entries into Bot operational memory. Idempotent backfill synced to local Markdown mirrors. Operator only.",
        _object(
            {
                "bot_id": _NON_EMPTY,
                "enable_globally": _BOOL,
            },
            [],
            closed=True,
        ),
        _object(
            {
                "migrated_specialists": _INT,
                "migrated_lessons": _INT,
                "migrated_scratchpads": _INT,
                "bots_updated": _array(_STR),
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.MACHINE,
    ),
)


def _summary_view(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "bot_id": doc["bot_id"],
        "doc_key": doc["doc_key"],
        "tier": guardrails.doc_tier(doc["doc_key"]),
        "sha256": doc["sha256"],
        "version": doc["version"],
        "chars": doc["chars"],
        "line_count": doc["line_count"],
        "updated_at": doc["updated_at"],
    }


def _doc_view(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "bot_id": doc["bot_id"],
        "doc_key": doc["doc_key"],
        "tier": guardrails.doc_tier(doc["doc_key"]),
        "content": doc["content"],
        "sha256": doc["sha256"],
        "version": doc["version"],
        "chars": doc["chars"],
        "line_count": doc["line_count"],
        "writers": doc.get("writers") or {},
        "tombstones": doc.get("tombstones") or [],
        "last_write_at": doc.get("last_write_at"),
        "updated_at": doc.get("updated_at"),
    }


def _history_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "bot_id": row["bot_id"],
        "doc_key": row["doc_key"],
        "version": row["version"],
        "batch_id": row.get("batch_id"),
        "prev_sha256": row.get("prev_sha256") or "",
        "new_sha256": row["new_sha256"],
        "actor": row.get("actor") or "system",
        "source_session": row.get("source_session"),
        "reason": row.get("reason") or "",
        "guardrail_events": row.get("guardrail_events") or [],
        "undone_at": row.get("undone_at"),
        "created_at": row.get("created_at"),
    }


async def run(server, operation, arguments, principal, headers):
    del principal, headers
    op_id = operation.operation_id
    runtime_root = getattr(server, "_runtime_root", None)
    claude_bin = getattr(server, "_claude_bin", "claude") or "claude"
    try:
        if op_id == "bot_memories.list":
            bot_id = guardrails.validate_bot_id(arguments["bot_id"])
            if arguments.get("reconcile_mirror", True):
                docs = await bot_memory.reconcile_bot_mirror(bot_id, runtime_root=runtime_root)
            else:
                docs = await db_bot_memories.list_memories(bot_id)
            return {
                "bot_id": bot_id,
                "mirror_dir": str(bot_memory.bot_mirror_dir(bot_id, runtime_root=runtime_root)),
                "documents": [_summary_view(d) for d in docs],
            }

        if op_id == "bot_memories.get":
            bot_id = guardrails.validate_bot_id(arguments["bot_id"])
            doc_key = guardrails.validate_doc_key(arguments["doc_key"])
            if arguments.get("reconcile_mirror", True):
                await bot_memory.reconcile_bot_mirror(bot_id, runtime_root=runtime_root)
            doc = await db_bot_memories.get_memory(bot_id, doc_key)
            history = await db_bot_memories.list_history(
                bot_id,
                doc_key,
                limit=int(arguments.get("history_limit", 30)),
            )
            if doc is None:
                empty = {
                    "bot_id": bot_id,
                    "doc_key": doc_key,
                    "content": "",
                    "sha256": "",
                    "version": 0,
                    "chars": 0,
                    "line_count": 0,
                    "writers": {},
                    "tombstones": [],
                    "last_write_at": None,
                    "updated_at": None,
                }
                return {"exists": False, "document": _doc_view(empty), "history": [_history_view(h) for h in history]}
            return {"exists": True, "document": _doc_view(doc), "history": [_history_view(h) for h in history]}

        if op_id == "bot_memories.update":
            bot_id = guardrails.validate_bot_id(arguments["bot_id"])
            doc_key = guardrails.validate_doc_key(arguments["doc_key"])
            saved, guardrail_events = await bot_memory.write_bot_memory(
                bot_id,
                doc_key,
                arguments["content"],
                actor="operator",
                reason=str(arguments.get("reason") or "operator edit"),
                expected_version=arguments.get("expected_version"),
                expected_sha256=arguments.get("expected_sha256"),
                runtime_root=runtime_root,
            )
            return {"document": _doc_view(saved), "guardrail_events": guardrail_events}

        if op_id == "bot_memories.undo":
            restored, undone_batch = await bot_memory.undo_bot_memory(
                arguments["bot_id"],
                doc_key=arguments.get("doc_key"),
                target_version=arguments.get("target_version"),
                batch_id=arguments.get("batch_id"),
                actor="operator",
                reason=str(arguments.get("reason") or "operator undo"),
                runtime_root=runtime_root,
            )
            return {
                "restored_documents": [_doc_view(d) for d in restored],
                "undone_batch_id": undone_batch,
            }

        if op_id == "bot_memories.tidy":
            return await bot_memory_tidy.run_bot_tidy(
                arguments["bot_id"],
                dry_run=bool(arguments.get("dry_run", True)),
                force=bool(arguments.get("force", True)),
                runtime_root=runtime_root,
                claude_bin=claude_bin,
            )

        if op_id == "bot_memories.converge":
            if arguments.get("enable_globally"):
                from ...db import system_settings as db_system_settings

                await db_system_settings.put_settings({"bot_memory.enabled": "true"})
            return await bot_memory.converge_legacy_memories(
                bot_id=arguments.get("bot_id"),
                runtime_root=runtime_root,
            )

        raise PublicOpError(ErrorCode.INVALID, f"unknown operation: {op_id}")
    except PublicOpError:
        raise
    except db_bot_memories.BotMemoryNotFound as exc:
        raise PublicOpError(ErrorCode.NOT_FOUND, str(exc)) from None
    except db_bot_memories.BotMemoryConflict as exc:
        raise PublicOpError(
            ErrorCode.CONFLICT,
            str(exc),
            details={
                "reason": exc.code,
                "current_version": exc.current_version,
                "current_sha256": exc.current_sha256,
                "last_writer": exc.last_writer,
            },
        ) from None
    except (guardrails.BotMemoryValidationError, ValueError) as exc:
        raise PublicOpError(ErrorCode.INVALID, str(exc)) from None
