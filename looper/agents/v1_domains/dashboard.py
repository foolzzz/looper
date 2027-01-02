"""Unified Linear-style Task Board & Task Workspace aggregation API (`/api/v1/dashboard/*`).

Zero duplicate task models: read-only projection over existing ``tasks``, ``work_items``,
``work_item_links``, ``live_workers``, ``task_user_gates``, ``worktree_diff_comments``,
``projects``, ``managers``, ``llm_records``, and ``execution_hosts``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from ...db import live_workers as db_live_workers
from ...db import managers as db_managers
from ...db import projects as db_projects
from ...db import task_archive as db_task_archive
from ...db import tasks as db_tasks
from ...db.connection import PoolNotInitializedError, get_pool
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..live_workers import serialize_worker
from ..ops import ErrorCode, OpError, PublicOpError

logger = logging.getLogger(__name__)

_NULL_INT: dict[str, Any] = {"type": ["integer", "null"]}
_NUM: dict[str, Any] = {"type": "number"}
_OPEN_OBJ: dict[str, Any] = {"type": "object", "additionalProperties": True}
_NULL_OPEN_OBJ: dict[str, Any] = {"type": ["object", "null"], "additionalProperties": True}

BOARD_COLUMNS = ("planned", "in_progress", "needs_you", "waiting", "done")
_COLUMN_SORT_ORDER = {"needs_you": 0, "in_progress": 1, "waiting": 2, "planned": 3, "done": 4}
_ACTIVE_WORKER_STATES = ("starting", "working")

_BOARD_COLUMN_ENUM = {"type": "string", "enum": list(BOARD_COLUMNS)}

_ACTIVE_WORKER_SUMMARY = _object(
    {
        "dispatch_id": _STR,
        "role_kind": _STR,
        "role_key": _STR,
        "title": _STR,
        "state": _STR,
        "tool_name": _NULL_STR,
        "args_summary": _NULL_STR,
        "current_activity": _NULL_STR,
        "current_activity_kind": _NULL_STR,
    },
    closed=True,
)

_PR_STATUS = _object(
    {
        "pr_number": _NULL_INT,
        "number": _NULL_INT,
        "url": _NULL_STR,
        "ci_status": _NULL_STR,
        "ci_state": _NULL_STR,
        "title": _NULL_STR,
        "label": _NULL_STR,
    },
    closed=True,
)

_NEEDS_YOU_OPTION = _object(
    {
        "key": _STR,
        "label": _STR,
        "description": _NULL_STR,
        "recommended": _BOOL,
    },
    ["key", "label"],
    closed=True,
)

_NEEDS_YOU_PAYLOAD = _object(
    {
        "item_id": _NULL_STR,
        "step_id": _NULL_STR,
        "source": _STR,
        "version": _NULL_INT,
        "title": _STR,
        "question": _STR,
        "prompt": _NULL_STR,
        "ask_id": _NULL_STR,
        "asks": _array(_OPEN_OBJ),
        "options": _array(_NEEDS_YOU_OPTION),
        "recommended_index": _NULL_INT,
        "recommended_key": _NULL_STR,
        "multi_select": _BOOL,
        "allow_free_text": _BOOL,
        "since": _NULL_STR,
    },
    ["item_id", "source", "question", "asks", "options", "recommended_index", "since"],
    closed=True,
)

_BOARD_ITEM = _object(
    {
        "card_id": _STR,
        "task_id": _NULL_STR,
        "work_item_id": _NULL_STR,
        "title": _STR,
        "summary": _STR,
        "board_column": _BOARD_COLUMN_ENUM,
        "task_status": _NULL_STR,
        "work_item_status": _NULL_STR,
        "priority": _STR,
        "project_id": _NULL_STR,
        "project_tag": _NULL_STR,
        "bot_id": _STR,
        "bot_tag": _STR,
        "active_workers": _array(_ACTIVE_WORKER_SUMMARY),
        "active_worker_count": _INT,
        "pr_status": {"type": ["object", "null"], "additionalProperties": True},
        "diff_changed_files": _NULL_INT,
        "diff_commented_files": _INT,
        "open_comment_count": _INT,
        "needs_you": {"type": ["object", "null"], "additionalProperties": True},
        "elapsed_seconds": _INT,
        "cost_usd": _NUM,
        "updated_at": _NULL_STR,
    },
    closed=True,
)

_COLUMN_COUNTS = _object(
    {
        "planned": _INT,
        "in_progress": _INT,
        "needs_you": _INT,
        "waiting": _INT,
        "done": _INT,
    },
    closed=True,
)

_TASK_BOARD_RES = _object(
    {
        "server_time": _STR,
        "columns": _COLUMN_COUNTS,
        "items": _array(_BOARD_ITEM),
    },
    closed=True,
)

_TASK_WORKSPACE_RES = _object(
    {
        "server_time": _STR,
        "task_id": _NULL_STR,
        "work_item_id": _NULL_STR,
        "title": _STR,
        "summary": _STR,
        "board_column": _BOARD_COLUMN_ENUM,
        "task_status": _NULL_STR,
        "work_item_status": _NULL_STR,
        "priority": _STR,
        "project_id": _NULL_STR,
        "project_tag": _NULL_STR,
        "bot_id": _STR,
        "bot_tag": _STR,
        "branch": _NULL_STR,
        "worktree_key": _NULL_STR,
        "work_dir": _NULL_STR,
        "execution_host": _NULL_OPEN_OBJ,
        "pr_status": _NULL_OPEN_OBJ,
        "diff_changed_files": _NULL_INT,
        "diff_commented_files": _INT,
        "open_comment_count": _INT,
        "elapsed_seconds": _INT,
        "cost_usd": _NUM,
        "needs_you": _NULL_OPEN_OBJ,
        "work_item": _NULL_OPEN_OBJ,
        "active_workers": _array(_ACTIVE_WORKER_SUMMARY),
    },
    closed=True,
)

RESULTS: dict[str, Any] = {}

OPERATIONS = (
    Operation(
        "dashboard.task_board",
        "POST",
        "/api/v1/dashboard/task_board",
        "Get unified Linear-style Task Board projection across tasks, work items, and live workers.",
        "Get unified Linear-style Task Board projection across tasks, work items, and live workers. "
        "Read-only aggregation merging tasks, linked work items, active worker micro-status, PR/CI status, "
        "diff counts, and inline Needs You decision payloads into 5 board columns.",
        _object(
            {
                "project_id": _NULL_STR,
                "bot_id": _NULL_STR,
                "needs_you_only": _BOOL,
                "include_done": _BOOL,
                "include_archived": _BOOL,
                "search": _NULL_STR,
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            [],
            closed=True,
        ),
        _TASK_BOARD_RES,
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "dashboard.task_workspace",
        "POST",
        "/api/v1/dashboard/task_workspace",
        "Get unified single-task workspace header metadata and active workers.",
        "Get unified single-task workspace header metadata and active workers. "
        "Resolve a task_id or work_item_id into a single workspace header payload (status, branch, worktree_key, "
        "execution_host, PR/CI, cost/elapsed, Needs You, and active workers).",
        _object(
            {
                "task_id": _NULL_STR,
                "work_item_id": _NULL_STR,
            },
            [],
            closed=True,
        ),
        _TASK_WORKSPACE_RES,
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
)


_IN_PROGRESS_TASK_STATUSES: frozenset[str] = frozenset(
    status
    for status, group in db_tasks.STATUS_GROUPS.items()
    if group is db_tasks.TaskGroup.IN_PROGRESS and status not in ("waiting", "pending")
)
_NEEDS_YOU_TASK_STATUSES: frozenset[str] = frozenset(
    status
    for status, group in db_tasks.STATUS_GROUPS.items()
    if group is db_tasks.TaskGroup.NEEDS_YOU
)
_PLANNED_TASK_STATUSES: frozenset[str] = frozenset({"draft", db_tasks.READY, "pending", "ready"})
_DONE_TASK_STATUSES: frozenset[str] = frozenset({"completed", "failed", "cancelled", "stopped"})


def classify_board_column(
    *,
    task_status: str | None = None,
    work_item_status: str | None = None,
    has_needs_you: bool = False,
    active_worker_count: int = 0,
) -> str:
    """Deterministic 5-column Linear state mapping without duplicating task models.

    Priority order: ``needs_you`` > ``in_progress`` > ``waiting`` > ``planned`` > ``done``.
    """
    t_status = (task_status or "").strip().lower()
    w_status = (work_item_status or "").strip().lower()

    if has_needs_you or w_status == "needs_you" or t_status in _NEEDS_YOU_TASK_STATUSES:
        return "needs_you"
    if t_status in _IN_PROGRESS_TASK_STATUSES or active_worker_count > 0 or w_status == "in_progress":
        return "in_progress"
    if t_status == "waiting" or w_status == "waiting":
        return "waiting"
    if t_status in _PLANNED_TASK_STATUSES or w_status == "planned":
        return "planned"
    if t_status in _DONE_TASK_STATUSES or w_status in ("done", "cancelled"):
        return "done"
    return "planned"


def publish_task_board_updated(
    broadcaster: Any,
    *,
    task_id: str | None = None,
    work_item_id: str | None = None,
    prev_column: str | None = None,
    next_column: str | None = None,
    needs_you_count: int | None = 0,
    active_worker_count: int | None = 0,
) -> None:
    """Publish a lightweight ``dashboard.task_board.updated`` SSE event for live column transitions."""
    publish_topic = getattr(broadcaster, "publish_topic", None) if broadcaster is not None else None
    if not callable(publish_topic):
        return
    payload: dict[str, Any] = {
        "task_id": task_id,
        "prev_column": prev_column,
        "next_column": next_column,
        "needs_you_count": int(needs_you_count) if needs_you_count is not None else None,
        "active_worker_count": int(active_worker_count) if active_worker_count is not None else None,
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    if work_item_id is not None:
        payload["work_item_id"] = work_item_id
    try:
        publish_topic(
            "dashboard.task_board.updated",
            payload,
            task_id=(str(task_id).strip() if task_id and str(task_id).strip() else "*"),
        )
    except Exception:
        logger.warning("failed to publish dashboard.task_board.updated event", exc_info=True)


async def resolve_work_item_board_projection(
    item: Mapping[str, Any],
    *,
    pool: Any = None,
) -> dict[str, Any]:
    """Compute real linked task status, active worker count, and board column for a work item event.

    Falls back to an invalidation-only projection (``next_column=None``,
    ``active_worker_count=None``) when database lookup fails, rather than
    fabricating placeholder zeroes or overwriting the linked task's live state.
    """
    wi_id = str(item.get("item_id") or "").strip() or None
    wi_status = str(item.get("status") or "").strip() or None
    linked_task_id: str | None = None
    raw_links = item.get("links")
    if isinstance(raw_links, Sequence) and not isinstance(raw_links, (str, bytes)):
        for lr in raw_links:
            if isinstance(lr, Mapping) and lr.get("target_kind") == "task" and lr.get("target_ref"):
                linked_task_id = str(lr["target_ref"]).strip() or None
                if linked_task_id:
                    break

    db = pool
    if db is None:
        try:
            db = get_pool()
        except PoolNotInitializedError:
            db = None

    if db is None:
        return {
            "task_id": linked_task_id,
            "work_item_id": wi_id,
            "next_column": None,
            "active_worker_count": None,
        }

    try:
        async with db.acquire() as conn:
            if linked_task_id is None and wi_id:
                row_tid = await conn.fetchval(
                    "SELECT target_ref FROM work_item_links WHERE item_id = $1 AND target_kind = 'task' LIMIT 1",
                    wi_id,
                )
                if row_tid:
                    linked_task_id = str(row_tid).strip() or None

            task_status: str | None = None
            open_gate_count = 0
            active_dispatch_ids: set[str] = set()
            if linked_task_id:
                trow = await conn.fetchrow("SELECT status FROM tasks WHERE id = $1", linked_task_id)
                if trow is not None:
                    task_status = str(trow["status"]) if trow.get("status") is not None else None
                gcount = await conn.fetchval(
                    "SELECT COUNT(*)::int FROM task_user_gates WHERE task_id = $1 AND state IN ('open', 'discussing')",
                    linked_task_id,
                )
                open_gate_count = int(gcount or 0)
                wrows = await db_live_workers.list_dispatches(
                    task_id=linked_task_id,
                    states=_ACTIVE_WORKER_STATES,
                    pool=conn,
                )
                for wr in wrows:
                    did = str(wr.get("dispatch_id") or wr.get("id") or "").strip()
                    if did:
                        active_dispatch_ids.add(did)

            wi_dispatch_id = str(item.get("worker_dispatch_id") or "").strip()
            if wi_dispatch_id and wi_dispatch_id not in active_dispatch_ids:
                wrow = await conn.fetchrow(
                    "SELECT id FROM live_worker_dispatches WHERE id = $1 AND state = ANY($2::text[])",
                    wi_dispatch_id,
                    list(_ACTIVE_WORKER_STATES),
                )
                if wrow is not None:
                    active_dispatch_ids.add(wi_dispatch_id)

            active_count = len(active_dispatch_ids)
            has_needs_you = (str(wi_status or "").strip().lower() == "needs_you") or open_gate_count > 0
            next_col = classify_board_column(
                task_status=task_status,
                work_item_status=wi_status,
                has_needs_you=has_needs_you,
                active_worker_count=active_count,
            )
            return {
                "task_id": linked_task_id,
                "work_item_id": wi_id,
                "next_column": next_col,
                "active_worker_count": active_count,
            }
    except Exception:
        logger.debug("dashboard: failed to resolve board projection for work item %s", wi_id, exc_info=True)
        return {
            "task_id": linked_task_id,
            "work_item_id": wi_id,
            "next_column": None,
            "active_worker_count": None,
        }


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _parse_json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {}


def _parse_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return parsed
        except ValueError:
            pass
    return []


def _parse_worker_activity(wire: Mapping[str, Any]) -> dict[str, Any]:
    activity = wire.get("current_activity")
    kind = wire.get("current_activity_kind")
    tool_name: str | None = None
    args_summary: str | None = None
    if kind == "tool" and isinstance(activity, str) and activity.strip():
        parts = activity.strip().split(" ", 1)
        tool_name = parts[0][:80]
        args_summary = parts[1][:160] if len(parts) > 1 else None
    return {
        "dispatch_id": str(wire["dispatch_id"]),
        "role_kind": str(wire.get("role_kind") or "work"),
        "role_key": str(wire.get("role_key") or "worker"),
        "title": str(wire.get("title") or wire["dispatch_id"]),
        "state": str(wire.get("state") or "working"),
        "tool_name": tool_name,
        "args_summary": args_summary,
        "current_activity": str(activity) if isinstance(activity, str) else None,
        "current_activity_kind": str(kind) if isinstance(kind, str) else None,
    }


def _format_pr_status(
    *,
    pr_number: Any,
    url: Any,
    ci_status: Any,
    title: Any,
) -> dict[str, Any]:
    num = int(pr_number) if isinstance(pr_number, int) and not isinstance(pr_number, bool) else None
    clean_url = str(url).strip() if isinstance(url, str) and url.strip() else None
    clean_ci = str(ci_status).strip() if isinstance(ci_status, str) and ci_status.strip() else None
    clean_title = str(title).strip() if isinstance(title, str) and title.strip() else None
    label = clean_title or (f"PR #{num}" if num is not None else None)
    return {
        "pr_number": num,
        "number": num,
        "url": clean_url,
        "ci_status": clean_ci,
        "ci_state": clean_ci,
        "title": clean_title,
        "label": label,
    }


def _extract_pr_status(links: Sequence[Mapping[str, Any]], config: Mapping[str, Any]) -> dict[str, Any] | None:
    for link in links:
        if link.get("target_kind") == "pr":
            meta = _parse_json_obj(link.get("metadata_json"))
            ref = str(link.get("target_ref") or "")
            pr_num = meta.get("pr_number") if meta.get("pr_number") is not None else meta.get("number")
            if pr_num is None and ref.isdigit():
                pr_num = int(ref)
            return _format_pr_status(
                pr_number=pr_num,
                url=meta.get("url") or (ref if ref.startswith("http") else None),
                ci_status=meta.get("ci_status") or meta.get("ci_state") or meta.get("status"),
                title=meta.get("title") or meta.get("label"),
            )
    pr_meta = config.get("pr") if isinstance(config.get("pr"), Mapping) else None
    if pr_meta:
        pr_num = pr_meta.get("number") if pr_meta.get("number") is not None else pr_meta.get("pr_number")
        return _format_pr_status(
            pr_number=pr_num,
            url=pr_meta.get("url"),
            ci_status=pr_meta.get("ci_status") or pr_meta.get("ci_state") or pr_meta.get("status"),
            title=pr_meta.get("title") or pr_meta.get("label"),
        )
    return None


def _normalize_ask_options(
    raw_options: Any,
    recommended_index: int | None,
) -> tuple[list[dict[str, Any]], str | None]:
    if not isinstance(raw_options, list):
        return [], None
    options: list[dict[str, Any]] = []
    recommended_key: str | None = None
    for idx, entry in enumerate(raw_options):
        if isinstance(entry, Mapping):
            raw_key = entry.get("key") or entry.get("id") or entry.get("value") or str(idx)
            raw_label = entry.get("label") or entry.get("title") or raw_key
            desc = entry.get("description")
            is_rec = bool(entry.get("recommended")) or (
                recommended_index is not None and idx == recommended_index
            )
            key = str(raw_key)
            if is_rec and recommended_key is None:
                recommended_key = key
            options.append({
                "key": key,
                "label": str(raw_label),
                "description": str(desc) if isinstance(desc, str) and desc else None,
                "recommended": is_rec,
            })
        elif isinstance(entry, str) and entry.strip():
            key = entry.strip()
            is_rec = recommended_index is not None and idx == recommended_index
            if is_rec and recommended_key is None:
                recommended_key = key
            options.append({
                "key": key,
                "label": key,
                "description": None,
                "recommended": is_rec,
            })
    return options, recommended_key


def _build_needs_you(
    work_item: Mapping[str, Any] | None,
    open_gates: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    if work_item is not None and str(work_item.get("status") or "").strip().lower() == "needs_you":
        asks = _parse_json_list(work_item.get("asks_json"))
        answers = _parse_json_list(work_item.get("answers_json"))
        answered_ids = {
            str(a.get("ask_id")) for a in answers if isinstance(a, Mapping) and a.get("ask_id")
        }
        pending_asks = [
            a for a in asks if isinstance(a, Mapping) and str(a.get("id") or "") not in answered_ids
        ]
        first_ask = pending_asks[0] if pending_asks else (asks[0] if asks and isinstance(asks[0], Mapping) else {})
        raw_rec_idx = first_ask.get("recommended_index") if isinstance(first_ask, Mapping) else None
        rec_idx = int(raw_rec_idx) if isinstance(raw_rec_idx, int) and not isinstance(raw_rec_idx, bool) else None
        options, rec_key = _normalize_ask_options(
            first_ask.get("options") if isinstance(first_ask, Mapping) else None,
            rec_idx,
        )
        title = str(work_item.get("title") or first_ask.get("question") or "Needs your decision")
        question = str(first_ask.get("question") or work_item.get("title") or "Needs your decision")
        prompt = str(first_ask.get("question") or work_item.get("summary") or "").strip() or None
        raw_version = work_item.get("version")
        version = int(raw_version) if isinstance(raw_version, int) and not isinstance(raw_version, bool) else None
        ask_id = str(first_ask.get("id") or "").strip() or None if isinstance(first_ask, Mapping) else None
        return {
            "item_id": str(work_item["item_id"]),
            "step_id": None,
            "source": "work_item",
            "version": version,
            "title": title,
            "question": question,
            "prompt": prompt,
            "ask_id": ask_id,
            "asks": pending_asks or [a for a in asks if isinstance(a, Mapping)],
            "options": options,
            "recommended_index": rec_idx,
            "recommended_key": rec_key,
            "multi_select": bool(first_ask.get("multi_select", False)) if isinstance(first_ask, Mapping) else False,
            "allow_free_text": bool(first_ask.get("allow_free_text", True)) if isinstance(first_ask, Mapping) else True,
            "since": _iso(work_item.get("needs_you_since") or work_item.get("updated_at")),
        }
    if open_gates:
        gate = open_gates[0]
        topic = str(gate.get("topic") or "Waiting for your reply")
        step_id = str(gate.get("step_id") or "").strip() or None
        return {
            "item_id": None,
            "step_id": step_id,
            "source": "user_gate",
            "version": None,
            "title": topic,
            "question": topic,
            "prompt": topic,
            "ask_id": None,
            "asks": [],
            "options": [],
            "recommended_index": None,
            "recommended_key": None,
            "multi_select": False,
            "allow_free_text": False,
            "since": _iso(gate.get("created_at")),
        }
    return None


def _elapsed_seconds(created_at: Any, completed_at: Any, now: datetime) -> int:
    if not isinstance(created_at, datetime):
        return 0
    end = completed_at if isinstance(completed_at, datetime) else now
    return max(0, int((end - created_at).total_seconds()))


def _task_title(row: Mapping[str, Any]) -> str:
    req = str(row.get("requirement") or "").strip()
    if not req:
        return str(row.get("id") or "Untitled task")
    first_line = req.splitlines()[0].strip()
    return first_line[:140] if first_line else str(row.get("id") or "Untitled task")


def _live_worker_pool(server: Any) -> Any:
    if server is None:
        return None
    return getattr(server, "_live_workers", None) or getattr(server, "live_workers", None)


async def build_task_board(
    *,
    server: Any = None,
    project_id: str | None = None,
    bot_id: str | None = None,
    needs_you_only: bool = False,
    include_done: bool = True,
    include_archived: bool = False,
    search: str | None = None,
    limit: int = 100,
    pool: Any = None,
) -> dict[str, Any]:
    """Build the unified Linear-style Task Board projection across tasks, work items, and live workers."""
    pool = pool or get_pool()
    now = datetime.now(timezone.utc)
    limit = max(1, min(int(limit), 200))
    project_filter = project_id.strip() if isinstance(project_id, str) and project_id.strip() else None
    bot_filter = bot_id.strip() if isinstance(bot_id, str) and bot_id.strip() else None
    search_lower = search.strip().lower() if isinstance(search, str) and search.strip() else None

    async with pool.acquire() as conn:
        # 1. Projects, managers, and archived task IDs
        proj_rows = await conn.fetch("SELECT id, name FROM projects")
        project_names = {str(r["id"]): str(r["name"] or r["id"]) for r in proj_rows}
        mgr_rows = await conn.fetch("SELECT id, name FROM managers")
        bot_names = {str(r["id"]): str(r["name"] or r["id"]) for r in mgr_rows}
        archived_task_ids: set[str] = (
            set()
            if include_archived or not hasattr(conn, "fetchval")
            else await db_task_archive.archived_ids(pool=conn)
        )

        # 2. Tasks (keep bounded SQL LIMIT for default queries, then backfill linked tasks before final pagination)
        candidate_limit = limit if (not needs_you_only and not search_lower) else max(limit, 200)
        t_clauses: list[str] = []
        t_args: list[Any] = []
        if project_filter:
            t_args.append(project_filter)
            t_clauses.append(f"project_id = ${len(t_args)}")
        if bot_filter:
            t_args.append(bot_filter)
            t_clauses.append(f"manager_id = ${len(t_args)}")
        if not include_done:
            t_clauses.append("status NOT IN ('completed', 'failed', 'cancelled', 'stopped')")
        if archived_task_ids:
            t_args.append(sorted(archived_task_ids))
            t_clauses.append(f"NOT (id = ANY(${len(t_args)}::text[]))")
        t_where = (" WHERE " + " AND ".join(t_clauses)) if t_clauses else ""
        t_args.append(candidate_limit)
        raw_task_rows = await conn.fetch(
            f"""
            SELECT id, requirement, status, phase, result_summary, error,
                   created_at, updated_at, completed_at, work_dir, workspace_dir,
                   workspace_base, project_id, manager_id, config
            FROM tasks
            {t_where}
            ORDER BY updated_at DESC
            LIMIT ${len(t_args)}
            """,
            *t_args,
        )
        task_rows = [r for r in raw_task_rows if str(r["id"]) not in archived_task_ids]
        fetched_task_ids = {str(r["id"]) for r in task_rows}

        # 3. Work Items
        w_clauses: list[str] = []
        w_args: list[Any] = []
        if project_filter:
            w_args.append(project_filter)
            w_clauses.append(f"project_id = ${len(w_args)}")
        if bot_filter:
            w_args.append(bot_filter)
            w_clauses.append(f"manager_id = ${len(w_args)}")
        if needs_you_only:
            w_clauses.append("status = 'needs_you'")
        elif not include_done:
            w_clauses.append("status NOT IN ('done', 'cancelled')")
        w_where = (" WHERE " + " AND ".join(w_clauses)) if w_clauses else ""
        w_args.append(candidate_limit)
        work_item_rows = await conn.fetch(
            f"""
            SELECT item_id, title, summary, status, priority, manager_id, project_id,
                   session_key, worker_dispatch_id, version, asks_json, answers_json,
                   needs_you_since, created_at, updated_at, closed_at
            FROM work_items
            {w_where}
            ORDER BY updated_at DESC
            LIMIT ${len(w_args)}
            """,
            *w_args,
        )

        work_item_ids = [str(r["item_id"]) for r in work_item_rows]
        links_by_item: dict[str, list[dict[str, Any]]] = {}
        item_by_task_id: dict[str, dict[str, Any]] = {}
        linked_item_ids: set[str] = set()
        archived_linked_item_ids: set[str] = set()
        if work_item_ids:
            link_rows = await conn.fetch(
                """
                SELECT item_id, target_kind, target_ref, relation, metadata_json
                FROM work_item_links
                WHERE item_id = ANY($1::text[])
                """,
                work_item_ids,
            )
            for lr in link_rows:
                item_id = str(lr["item_id"])
                links_by_item.setdefault(item_id, []).append(dict(lr))

        # Backfill tasks referenced by fetched work items that fell outside the initial task window
        missing_linked_task_ids: list[str] = []
        seen_missing: set[str] = set()
        for links in links_by_item.values():
            for lr in links:
                if lr["target_kind"] == "task":
                    tid = str(lr["target_ref"])
                    if tid not in fetched_task_ids and tid not in archived_task_ids and tid not in seen_missing:
                        seen_missing.add(tid)
                        missing_linked_task_ids.append(tid)
        if missing_linked_task_ids:
            mt_clauses = ["id = ANY($1::text[])"]
            mt_args: list[Any] = [missing_linked_task_ids]
            if project_filter:
                mt_args.append(project_filter)
                mt_clauses.append(f"project_id = ${len(mt_args)}")
            if bot_filter:
                mt_args.append(bot_filter)
                mt_clauses.append(f"manager_id = ${len(mt_args)}")
            if not include_done:
                mt_clauses.append("status NOT IN ('completed', 'failed', 'cancelled', 'stopped')")
            extra_rows = await conn.fetch(
                f"""
                SELECT id, requirement, status, phase, result_summary, error,
                       created_at, updated_at, completed_at, work_dir, workspace_dir,
                       workspace_base, project_id, manager_id, config
                FROM tasks
                WHERE {' AND '.join(mt_clauses)}
                """,
                *mt_args,
            )
            for er in extra_rows:
                etid = str(er["id"])
                if etid not in fetched_task_ids and etid not in archived_task_ids:
                    task_rows.append(er)
                    fetched_task_ids.add(etid)

        work_items_by_id = {str(r["item_id"]): dict(r) for r in work_item_rows}
        for item_id, links in links_by_item.items():
            for lr in links:
                if lr["target_kind"] == "task":
                    tid = str(lr["target_ref"])
                    if tid in archived_task_ids:
                        archived_linked_item_ids.add(item_id)
                        break
                    if tid in fetched_task_ids and tid not in item_by_task_id:
                        item_by_task_id[tid] = work_items_by_id[item_id]
                        linked_item_ids.add(item_id)

        # 4. Active live workers
        worker_rows = await db_live_workers.list_dispatches(
            states=_ACTIVE_WORKER_STATES,
            pool=conn,
        )
        live_pool = _live_worker_pool(server)
        workers_by_task: dict[str, list[dict[str, Any]]] = {}
        workers_by_dispatch: dict[str, dict[str, Any]] = {}
        for wr in worker_rows:
            wdict = dict(wr)
            dispatch_id = str(wdict.get("dispatch_id") or wdict.get("id") or "")
            handle = live_pool.get(dispatch_id) if live_pool is not None and hasattr(live_pool, "get") else None
            wire = serialize_worker(wdict, live_handle=handle)
            summary = _parse_worker_activity(wire)
            workers_by_dispatch[dispatch_id] = summary
            if wire.get("task_id"):
                workers_by_task.setdefault(str(wire["task_id"]), []).append(summary)

        # 5. Open user gates per task
        task_ids = [str(r["id"]) for r in task_rows]
        gates_by_task: dict[str, list[dict[str, Any]]] = {}
        costs_by_task: dict[str, float] = {}
        if task_ids:
            gate_rows = await conn.fetch(
                """
                SELECT step_id, task_id, topic, created_at
                FROM task_user_gates
                WHERE task_id = ANY($1::text[]) AND state IN ('open', 'discussing')
                ORDER BY created_at ASC
                """,
                task_ids,
            )
            for gr in gate_rows:
                gates_by_task.setdefault(str(gr["task_id"]), []).append(dict(gr))

            cost_rows = await conn.fetch(
                """
                SELECT task_id, COALESCE(SUM(cost_usd), 0)::double precision AS total_cost
                FROM llm_records
                WHERE task_id = ANY($1::text[])
                GROUP BY task_id
                """,
                task_ids,
            )
            for cr in cost_rows:
                costs_by_task[str(cr["task_id"])] = round(float(cr["total_cost"] or 0.0), 6)

        # 6. Open worktree diff comments by worktree_key
        comment_rows = await conn.fetch(
            """
            SELECT worktree_key, COUNT(*)::int AS open_count, COUNT(DISTINCT file_path)::int AS file_count
            FROM worktree_diff_comments
            WHERE status = 'open'
            GROUP BY worktree_key
            """
        )
        diff_comments_by_key = {
            str(r["worktree_key"]): (int(r["open_count"]), int(r["file_count"])) for r in comment_rows
        }

    # Assemble unified deduplicated cards
    cards: list[dict[str, Any]] = []
    for tr in task_rows:
        t = dict(tr)
        tid = str(t["id"])
        wi = item_by_task_id.get(tid)
        wi_id = str(wi["item_id"]) if wi is not None else None
        links = links_by_item.get(wi_id, []) if wi_id else []
        config = _parse_json_obj(t.get("config"))
        active_workers = list(workers_by_task.get(tid, []))
        if wi and wi.get("worker_dispatch_id"):
            wd = workers_by_dispatch.get(str(wi["worker_dispatch_id"]))
            if wd and all(w["dispatch_id"] != wd["dispatch_id"] for w in active_workers):
                active_workers.append(wd)

        needs_you = _build_needs_you(wi, gates_by_task.get(tid, []))
        board_column = classify_board_column(
            task_status=t.get("status"),
            work_item_status=wi.get("status") if wi else None,
            has_needs_you=needs_you is not None,
            active_worker_count=len(active_workers),
        )
        wt_key = str(t.get("workspace_dir") or t.get("work_dir") or "").strip()
        open_comments, commented_files = diff_comments_by_key.get(wt_key, (0, 0))
        raw_changed = config.get("diff_changed_files")
        diff_changed_files = (
            int(raw_changed)
            if isinstance(raw_changed, int) and not isinstance(raw_changed, bool)
            else None
        )

        proj_id = t.get("project_id")
        mgr_id = str(t.get("manager_id") or "manager")
        title = str(wi["title"]) if wi and wi.get("title") else _task_title(t)
        summary = str(wi["summary"]) if wi and wi.get("summary") else str(t.get("result_summary") or "")

        cards.append({
            "card_id": f"task:{tid}",
            "task_id": tid,
            "work_item_id": wi_id,
            "title": title,
            "summary": summary,
            "board_column": board_column,
            "task_status": str(t["status"]),
            "work_item_status": str(wi["status"]) if wi else None,
            "priority": str(wi.get("priority") or "normal") if wi else "normal",
            "project_id": proj_id,
            "project_tag": project_names.get(str(proj_id), str(proj_id)) if proj_id else None,
            "bot_id": mgr_id,
            "bot_tag": bot_names.get(mgr_id, mgr_id),
            "active_workers": active_workers,
            "active_worker_count": len(active_workers),
            "pr_status": _extract_pr_status(links, config),
            "diff_changed_files": diff_changed_files,
            "diff_commented_files": commented_files,
            "open_comment_count": open_comments,
            "needs_you": needs_you,
            "elapsed_seconds": _elapsed_seconds(t.get("created_at"), t.get("completed_at"), now),
            "cost_usd": costs_by_task.get(tid, 0.0),
            "updated_at": _iso(t.get("updated_at")),
        })

    # Standalone Work Items not linked to any fetched or archived task
    for wr in work_item_rows:
        wi = dict(wr)
        wi_id = str(wi["item_id"])
        if wi_id in linked_item_ids or wi_id in archived_linked_item_ids:
            continue
        links = links_by_item.get(wi_id, [])
        active_workers = []
        if wi.get("worker_dispatch_id") and str(wi["worker_dispatch_id"]) in workers_by_dispatch:
            active_workers.append(workers_by_dispatch[str(wi["worker_dispatch_id"])])
        needs_you = _build_needs_you(wi, [])
        board_column = classify_board_column(
            task_status=None,
            work_item_status=wi.get("status"),
            has_needs_you=needs_you is not None,
            active_worker_count=len(active_workers),
        )
        proj_id = wi.get("project_id")
        mgr_id = str(wi.get("manager_id") or "manager")
        cards.append({
            "card_id": f"work_item:{wi_id}",
            "task_id": None,
            "work_item_id": wi_id,
            "title": str(wi["title"]),
            "summary": str(wi.get("summary") or ""),
            "board_column": board_column,
            "task_status": None,
            "work_item_status": str(wi["status"]),
            "priority": str(wi.get("priority") or "normal"),
            "project_id": proj_id,
            "project_tag": project_names.get(str(proj_id), str(proj_id)) if proj_id else None,
            "bot_id": mgr_id,
            "bot_tag": bot_names.get(mgr_id, mgr_id),
            "active_workers": active_workers,
            "active_worker_count": len(active_workers),
            "pr_status": _extract_pr_status(links, {}),
            "diff_changed_files": None,
            "diff_commented_files": 0,
            "open_comment_count": 0,
            "needs_you": needs_you,
            "elapsed_seconds": _elapsed_seconds(wi.get("created_at"), wi.get("closed_at"), now),
            "cost_usd": 0.0,
            "updated_at": _iso(wi.get("updated_at")),
        })

    # Apply search and needs_you_only filters
    if search_lower:
        cards = [
            c for c in cards
            if search_lower in c["title"].lower()
            or search_lower in c["summary"].lower()
            or (c["task_id"] and search_lower in c["task_id"].lower())
            or (c["work_item_id"] and search_lower in c["work_item_id"].lower())
            or (c["project_tag"] and search_lower in c["project_tag"].lower())
        ]
    if needs_you_only:
        cards = [c for c in cards if c["board_column"] == "needs_you"]

    # Sort: needs_you first, then in_progress, waiting, planned, done; newest updated_at first within column
    cards.sort(key=lambda c: (_COLUMN_SORT_ORDER.get(c["board_column"], 9), -(datetime.fromisoformat(c["updated_at"]).timestamp() if c["updated_at"] else 0.0)))
    cards = cards[:limit]

    columns = {col: 0 for col in BOARD_COLUMNS}
    for card in cards:
        columns[card["board_column"]] = columns.get(card["board_column"], 0) + 1

    return {
        "server_time": now.isoformat(),
        "columns": columns,
        "items": cards,
    }


async def build_task_workspace(
    *,
    server: Any = None,
    task_id: str | None = None,
    work_item_id: str | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    """Resolve a task_id or work_item_id into the unified Task Workspace header payload."""
    tid = task_id.strip() if isinstance(task_id, str) and task_id.strip() else None
    wi_id = work_item_id.strip() if isinstance(work_item_id, str) and work_item_id.strip() else None
    if not tid and not wi_id:
        raise PublicOpError(ErrorCode.INVALID, "provide task_id or work_item_id")

    pool = pool or get_pool()
    now = datetime.now(timezone.utc)

    async with pool.acquire() as conn:
        wi: dict[str, Any] | None = None
        task: dict[str, Any] | None = None
        links: list[dict[str, Any]] = []

        if wi_id:
            wrow = await conn.fetchrow("SELECT * FROM work_items WHERE item_id = $1", wi_id)
            if wrow is None:
                raise PublicOpError(ErrorCode.NOT_FOUND, f"work item not found: {wi_id}")
            wi = dict(wrow)
            lrows = await conn.fetch(
                "SELECT item_id, target_kind, target_ref, relation, metadata_json FROM work_item_links WHERE item_id = $1",
                wi_id,
            )
            links = [dict(r) for r in lrows]
            linked_task_ids = {
                str(lr["target_ref"]) for lr in links if lr["target_kind"] == "task" and lr.get("target_ref")
            }
            if tid:
                if tid not in linked_task_ids:
                    raise PublicOpError(
                        ErrorCode.INVALID,
                        f"work_item_id {wi_id} is not linked to task_id {tid}",
                    )
            else:
                for lr in links:
                    if lr["target_kind"] == "task" and lr.get("target_ref"):
                        tid = str(lr["target_ref"])
                        break

        if tid:
            trow = await conn.fetchrow(
                """
                SELECT id, requirement, status, phase, result_summary, error,
                       created_at, updated_at, completed_at, work_dir, workspace_dir,
                       workspace_base, project_id, manager_id, config
                FROM tasks WHERE id = $1
                """,
                tid,
            )
            if trow is None:
                if task_id is not None and task_id.strip():
                    raise PublicOpError(ErrorCode.NOT_FOUND, f"task not found: {tid}")
                if wi is None:
                    raise PublicOpError(ErrorCode.NOT_FOUND, f"task not found: {tid}")
            if trow is not None:
                task = dict(trow)
                if wi is None:
                    linked_wi_id = await conn.fetchval(
                        "SELECT item_id FROM work_item_links WHERE target_kind = 'task' AND target_ref = $1 LIMIT 1",
                        tid,
                    )
                    if linked_wi_id:
                        wrow = await conn.fetchrow("SELECT * FROM work_items WHERE item_id = $1", linked_wi_id)
                        if wrow is not None:
                            wi = dict(wrow)
                            wi_id = str(wi["item_id"])
                            lrows = await conn.fetch(
                                "SELECT item_id, target_kind, target_ref, relation, metadata_json "
                                "FROM work_item_links WHERE item_id = $1",
                                wi_id,
                            )
                            links = [dict(r) for r in lrows]

        proj_id = (task.get("project_id") if task else None) or (wi.get("project_id") if wi else None)
        mgr_id = str((task.get("manager_id") if task else None) or (wi.get("manager_id") if wi else None) or "manager")
        project_tag = await conn.fetchval("SELECT name FROM projects WHERE id = $1", proj_id) if proj_id else None
        bot_tag = await conn.fetchval("SELECT name FROM managers WHERE id = $1", mgr_id) or mgr_id

        # Active workers
        live_pool = _live_worker_pool(server)
        active_workers: list[dict[str, Any]] = []
        if tid:
            wrows = await db_live_workers.list_dispatches(
                task_id=tid,
                states=_ACTIVE_WORKER_STATES,
                pool=conn,
            )
            for wr in wrows:
                wdict = dict(wr)
                did = str(wdict.get("dispatch_id") or wdict.get("id") or "")
                handle = live_pool.get(did) if live_pool is not None and hasattr(live_pool, "get") else None
                active_workers.append(_parse_worker_activity(serialize_worker(wdict, live_handle=handle)))

        gates = []
        cost_usd = 0.0
        if tid:
            grows = await conn.fetch(
                "SELECT step_id, task_id, topic, created_at FROM task_user_gates "
                "WHERE task_id = $1 AND state IN ('open', 'discussing') ORDER BY created_at ASC",
                tid,
            )
            gates = [dict(r) for r in grows]
            cost_val = await conn.fetchval(
                "SELECT COALESCE(SUM(cost_usd), 0)::double precision FROM llm_records WHERE task_id = $1",
                tid,
            )
            cost_usd = round(float(cost_val or 0.0), 6)

        config = _parse_json_obj(task.get("config")) if task else {}
        worktree_key = str((task.get("workspace_dir") or task.get("work_dir")) if task else "").strip() or None
        open_comments = 0
        commented_files = 0
        if worktree_key:
            crow = await conn.fetchrow(
                "SELECT COUNT(*)::int AS open_count, COUNT(DISTINCT file_path)::int AS file_count "
                "FROM worktree_diff_comments WHERE worktree_key = $1 AND status = 'open'",
                worktree_key,
            )
            if crow:
                open_comments = int(crow["open_count"] or 0)
                commented_files = int(crow["file_count"] or 0)
        raw_changed = config.get("diff_changed_files")
        diff_changed_files = (
            int(raw_changed)
            if isinstance(raw_changed, int) and not isinstance(raw_changed, bool)
            else None
        )

        execution_host: dict[str, Any] | None = None
        host_ref = config.get("execution_host") or config.get("execution_host_id")
        if isinstance(host_ref, str) and host_ref.strip():
            hrow = await conn.fetchrow(
                "SELECT host_id, name, host_kind, ssh_host, remote_workdir, enabled, last_doctor_status "
                "FROM execution_hosts WHERE host_id = $1 OR name = $1 LIMIT 1",
                host_ref.strip(),
            )
            if hrow:
                execution_host = {
                    "host_id": str(hrow["host_id"]),
                    "name": str(hrow["name"] or hrow["host_id"]),
                    "host_kind": str(hrow["host_kind"]) if hrow.get("host_kind") is not None else None,
                    "ssh_host": str(hrow["ssh_host"]) if hrow.get("ssh_host") is not None else None,
                    "remote_workdir": str(hrow["remote_workdir"]) if hrow.get("remote_workdir") is not None else None,
                    "enabled": bool(hrow.get("enabled", True)),
                    "last_doctor_status": (
                        str(hrow["last_doctor_status"]) if hrow.get("last_doctor_status") is not None else None
                    ),
                }

    needs_you = _build_needs_you(wi, gates)
    board_column = classify_board_column(
        task_status=task.get("status") if task else None,
        work_item_status=wi.get("status") if wi else None,
        has_needs_you=needs_you is not None,
        active_worker_count=len(active_workers),
    )

    wi_view = None
    if wi is not None:
        wi_view = {
            "item_id": str(wi["item_id"]),
            "title": str(wi["title"]),
            "summary": str(wi.get("summary") or ""),
            "status": str(wi["status"]),
            "priority": str(wi.get("priority") or "normal"),
            "asks": _parse_json_list(wi.get("asks_json")),
            "answers": _parse_json_list(wi.get("answers_json")),
            "updated_at": _iso(wi.get("updated_at")),
        }

    return {
        "server_time": now.isoformat(),
        "task_id": tid,
        "work_item_id": wi_id,
        "title": str(wi["title"]) if wi and wi.get("title") else (_task_title(task) if task else ""),
        "summary": str(wi["summary"]) if wi and wi.get("summary") else str((task or {}).get("result_summary") or ""),
        "board_column": board_column,
        "task_status": str(task["status"]) if task else None,
        "work_item_status": str(wi["status"]) if wi else None,
        "priority": str(wi.get("priority") or "normal") if wi else "normal",
        "project_id": proj_id,
        "project_tag": str(project_tag) if project_tag else (str(proj_id) if proj_id else None),
        "bot_id": mgr_id,
        "bot_tag": str(bot_tag),
        "branch": str(config.get("branch") or (task.get("workspace_base") if task else "") or "").strip() or None,
        "worktree_key": worktree_key,
        "work_dir": str((task.get("work_dir") if task else "") or "").strip() or None,
        "execution_host": execution_host,
        "pr_status": _extract_pr_status(links, config),
        "diff_changed_files": diff_changed_files,
        "diff_commented_files": commented_files,
        "open_comment_count": open_comments,
        "elapsed_seconds": _elapsed_seconds(
            (task or wi or {}).get("created_at"),
            (task or {}).get("completed_at") or (wi or {}).get("closed_at"),
            now,
        ),
        "cost_usd": cost_usd,
        "needs_you": needs_you,
        "work_item": wi_view,
        "active_workers": active_workers,
    }


async def run(
    server: Any,
    operation: Operation,
    arguments: dict[str, Any],
    principal: Any,
    headers: Any,
) -> dict[str, Any]:
    del principal, headers
    op_id = operation.operation_id
    if op_id == "dashboard.task_board":
        return await build_task_board(
            server=server,
            project_id=arguments.get("project_id"),
            bot_id=arguments.get("bot_id"),
            needs_you_only=bool(arguments.get("needs_you_only", False)),
            include_done=bool(arguments.get("include_done", True)),
            include_archived=bool(arguments.get("include_archived", False)),
            search=arguments.get("search"),
            limit=int(arguments.get("limit") or 100),
        )
    if op_id == "dashboard.task_workspace":
        return await build_task_workspace(
            server=server,
            task_id=arguments.get("task_id"),
            work_item_id=arguments.get("work_item_id"),
        )
    raise OpError(ErrorCode.NOT_FOUND, f"unknown dashboard operation: {op_id}")
