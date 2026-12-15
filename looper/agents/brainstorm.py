"""Multi-Model Brainstorm Room engine.

Orchestrates structured multi-profile brainstorming across 2-4 configured Agent
Profiles:
1. Blind parallel Round 1 proposals (each seat sees only the topic and its lens);
2. Optional parallel Round 2 cross-critique (all seats read Round 1 proposals);
3. Targeted ``@seat`` / ``@all`` follow-up turns bounded by ``max_hops`` (1-2) and
   a soft USD budget cap (default ``$2.00``);
4. Moderator consensus/disagreement synthesis into structured Markdown;
5. 1-click ERD file export (confined to ``<work_dir>/docs/``) and governed task
   conversion via ``projects.create_task_core``.

RFC 0001 compliance: zero hardcoded model names, runtimes, or direct provider
SDK calls. Every seat and moderator strictly references a configured Agent
Profile ID resolved via ``profile_registry`` and executed through
``load_agent_settings`` + ``model_call.call(ChildCall(...))``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..db import brainstorm_rooms as db_rooms
from ..db import projects as db_projects
from . import model_call, profile_registry, projects
from .agent_settings import AgentSettings, AgentType, SettingsError, load_agent_settings
from .ops import ErrorCode, OpError
from .spawn import MIN_RUN_USD, ChildRun, SpawnKind, SpawnParent
from .system_prompt import SystemPrompt, compose_system_prompt, prompt_layers

logger = logging.getLogger(__name__)

MIN_SEATS = 2
MAX_SEATS = 4
MIN_HOPS = 1
MAX_HOPS = 2
DEFAULT_MAX_HOPS = 2
MIN_BUDGET_USD = 0.05
MAX_BUDGET_USD = 50.0
DEFAULT_BUDGET_CAP_USD = 2.0

MAX_TITLE_CHARS = 200
MAX_TOPIC_CHARS = 16_000
MAX_SEAT_ID_CHARS = 40
MAX_SEAT_LABEL_CHARS = 64
MAX_LENS_CHARS = 500
MAX_QUESTION_CHARS = 8_000
MAX_REQUIREMENT_CHARS = 30_000
TURN_TIMEOUT_SEC = 180.0

_SEAT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")
_SLUG_RE = re.compile(r"[^A-Za-z0-9_-]+")
_MENTION_RE = re.compile(r"@([A-Za-z0-9_.\-\u4e00-\u9fff]+)")

LENS_PRESETS: tuple[dict[str, str], ...] = (
    {
        "key": "architecture",
        "label": "架构权衡",
        "lens": "重点从系统架构、模块边界、可扩展性、演进成本与长期可维护性角度提出方案并明确取舍。",
    },
    {
        "key": "performance_cost",
        "label": "性能成本",
        "lens": "重点从延迟预算、吞吐容量、资源/Token 成本、缓存与降级策略角度量化评估方案。",
    },
    {
        "key": "risk_adversarial",
        "label": "风险对抗",
        "lens": "重点从安全边界、单点故障、并发竞争、数据一致性与最坏失效场景挑战假设并给出兜底设计。",
    },
    {
        "key": "minimal_delivery",
        "label": "极简落地",
        "lens": "重点从最小可行实现、最小改动面、低故障半径、灰度上线与快速验收角度提出可落地路径。",
    },
)

_SEAT_SYSTEM_BASE = (
    "You are a specialist participant in a structured multi-model technical brainstorm room. "
    "Respond directly with crisp, actionable engineering analysis in the language of the topic. "
    "Do not invent external facts or cite tools you do not have."
)

_MODERATOR_SYSTEM_BASE = (
    "You are the impartial Moderator of a multi-model technical brainstorm room. "
    "Synthesize all participant proposals, cross-critiques, and follow-up clarifications into a "
    "clear, decision-ready Markdown document containing these exact headings:\n"
    "## 共识结论\n"
    "## 核心分歧与取舍\n"
    "## 推荐方案\n"
    "## 风险与验收项\n"
    "Ground every point in what the seats actually argued and highlight concrete trade-offs."
)


@dataclass(frozen=True)
class TurnRequest:
    """One bounded, tool-less model turn inside a brainstorm room."""

    room_id: str
    role_kind: str  # "seat" | "moderator"
    seat_id: str | None
    seat_label: str
    profile_id: str
    system_prompt: str
    prompt: str
    budget_usd: float
    round_no: int
    hop: int = 0
    blind: bool = False


@dataclass(frozen=True)
class TurnResult:
    """Outcome of a single brainstorm model turn."""

    content: str
    cost_usd: float = 0.0
    record_id: int | None = None
    status: str = "completed"  # "completed" | "failed"
    error: str = ""
    profile_id: str | None = None


TurnRunner = Callable[[TurnRequest], Awaitable[TurnResult]]


def _remaining_budget(room: Mapping[str, Any]) -> float:
    cap = float(room.get("budget_cap_usd", DEFAULT_BUDGET_CAP_USD))
    spent = float(room.get("spent_usd", 0.0))
    return round(max(0.0, cap - spent), 6)


def _current_hop(messages: Sequence[Mapping[str, Any]]) -> int:
    return max((int(m.get("hop", 0)) for m in messages), default=0)


def _next_round_no(messages: Sequence[Mapping[str, Any]], *, minimum: int = 1) -> int:
    highest = max((int(m.get("round_no", 0)) for m in messages), default=0)
    return max(minimum, highest + 1)


def _check_budget_available(room: Mapping[str, Any]) -> float:
    cap = float(room.get("budget_cap_usd", DEFAULT_BUDGET_CAP_USD))
    spent = float(room.get("spent_usd", 0.0))
    remaining = round(cap - spent, 6)
    if remaining <= 0.0:
        raise OpError(
            ErrorCode.CONFLICT,
            f"budget_exceeded: room spent ${spent:.2f} of ${cap:.2f} USD budget cap",
            details={
                "reason": "budget_exceeded",
                "spent_usd": round(spent, 6),
                "budget_cap_usd": round(cap, 6),
            },
        )
    return remaining


def _derive_seat_id(raw_id: Any, label: str, index: int, seen: set[str]) -> str:
    if isinstance(raw_id, str) and raw_id.strip():
        candidate = raw_id.strip()
        if not _SEAT_ID_RE.fullmatch(candidate):
            raise OpError(
                ErrorCode.INVALID,
                f"seat #{index}: seat_id {candidate!r} must match [A-Za-z0-9][A-Za-z0-9_.-]{{0,39}}",
                field="seats",
            )
        if candidate.casefold() in seen:
            raise OpError(
                ErrorCode.INVALID,
                f"duplicate seat_id {candidate!r}",
                field="seats",
            )
        seen.add(candidate.casefold())
        return candidate
    cleaned = _SLUG_RE.sub("-", label).strip("-_")[:28]
    base = cleaned if cleaned and cleaned[0].isalnum() else f"seat-{index}"
    candidate = base
    suffix = 2
    while candidate.casefold() in seen:
        tag = f"-{suffix}"
        candidate = f"{base[:MAX_SEAT_ID_CHARS - len(tag)]}{tag}"
        suffix += 1
    seen.add(candidate.casefold())
    return candidate


async def _validate_profile_id(profile_id: Any, *, field: str) -> str:
    if not isinstance(profile_id, str) or not profile_id.strip():
        raise OpError(ErrorCode.INVALID, f"{field} must be a non-empty configured Agent Profile ID", field=field)
    pid = profile_id.strip()
    try:
        await profile_registry.check_selection(pid, [AgentType.ADVISOR.value])
    except profile_registry.RegistryError as exc:
        raise OpError(ErrorCode.INVALID, f"profile_id {pid!r}: {exc}", field=field) from None
    return pid


async def _normalize_seats(raw_seats: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_seats, list):
        raise OpError(ErrorCode.INVALID, f"seats must be a list of {MIN_SEATS} to {MAX_SEATS} participants", field="seats")
    if not (MIN_SEATS <= len(raw_seats) <= MAX_SEATS):
        raise OpError(
            ErrorCode.INVALID,
            f"seats must contain between {MIN_SEATS} and {MAX_SEATS} participants (got {len(raw_seats)})",
            field="seats",
        )
    seen_ids: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_seats, start=1):
        if not isinstance(item, Mapping):
            raise OpError(ErrorCode.INVALID, f"seat #{idx} must be an object", field="seats")
        raw_label = item.get("label") or item.get("name") or item.get("seat_id") or f"Seat {idx}"
        if not isinstance(raw_label, str) or not raw_label.strip():
            raise OpError(ErrorCode.INVALID, f"seat #{idx}: label is required", field="seats")
        label = " ".join(raw_label.split())
        if len(label) > MAX_SEAT_LABEL_CHARS:
            raise OpError(
                ErrorCode.INVALID,
                f"seat #{idx}: label must be at most {MAX_SEAT_LABEL_CHARS} characters",
                field="seats",
            )
        seat_id = _derive_seat_id(item.get("seat_id"), label, idx, seen_ids)
        pid = await _validate_profile_id(item.get("profile_id"), field="seats")
        raw_lens = item.get("lens")
        lens = ""
        if raw_lens is not None:
            if not isinstance(raw_lens, str):
                raise OpError(ErrorCode.INVALID, f"seat #{idx}: lens must be a string", field="seats")
            lens = raw_lens.strip()
            if len(lens) > MAX_LENS_CHARS:
                raise OpError(
                    ErrorCode.INVALID,
                    f"seat #{idx}: lens must be at most {MAX_LENS_CHARS} characters",
                    field="seats",
                )
        normalized.append({
            "seat_id": seat_id,
            "label": label,
            "profile_id": pid,
            "lens": lens,
        })
    return normalized


async def _default_moderator_profile_id() -> str:
    """Resolve the active configured ``manager`` Agent Profile ID when no moderator override is set."""
    settings = await load_agent_settings(AgentType.MANAGER, static=True)
    return settings.profile.id


def _build_system_prompt(settings: AgentSettings, role_prompt: str, *, contract_name: str) -> SystemPrompt:
    custom = settings.profile.custom_prompt
    text = compose_system_prompt(role_prompt, custom_prompt=custom, contract="")
    return SystemPrompt(
        text,
        prompt_layers(
            role_id=AgentType.ADVISOR.value,
            role=role_prompt,
            recommended=True,
            contract_name=contract_name,
            contract="",
            custom_prompt=custom,
        ),
    )


def _default_runtime_root(runtime_root: Path | None) -> Path:
    if runtime_root is not None:
        return Path(runtime_root)
    return Path(tempfile.gettempdir()) / "looper-brainstorm-runtime"


async def _run_model_turn(
    request: TurnRequest,
    *,
    runtime_root: Path | None = None,
    claude_bin: str = "claude",
) -> TurnResult:
    """Execute one isolated, tool-less model turn through Looper's RFC 0001 seam."""
    try:
        resolved = await load_agent_settings(AgentType.ADVISOR, profile_id=request.profile_id, wait=True)
    except SettingsError as exc:
        return TurnResult(
            content=f"[Turn failed: {exc}]",
            cost_usd=0.0,
            record_id=None,
            status="failed",
            error=str(exc),
            profile_id=request.profile_id,
        )

    cap_usd = max(MIN_RUN_USD, round(float(request.budget_usd), 6))
    root = _default_runtime_root(runtime_root)
    await asyncio.to_thread(root.mkdir, parents=True, exist_ok=True)
    contract_name = "BRAINSTORM_MODERATOR" if request.role_kind == "moderator" else "BRAINSTORM_SEAT"
    child = ChildRun(
        SpawnKind.ADVISOR,
        _build_system_prompt(resolved, request.system_prompt, contract_name=contract_name),
        request.prompt,
        TURN_TIMEOUT_SEC,
        max_turns=1,
        role=AgentType.ADVISOR,
        use_id="advisor",
        private=True,
    )
    call_req = model_call.ChildCall(
        child,
        SpawnParent(None),
        resolved,
        cap_usd,
        root,
        claude_bin,
    )

    from .cost_guard import Denied, Held

    try:
        done = await model_call.call(call_req, parse=lambda text: text.strip())
    except (Denied, Held) as exc:
        return TurnResult(
            content=f"[Turn blocked: {exc}]",
            cost_usd=0.0,
            record_id=None,
            status="failed",
            error=str(exc),
            profile_id=request.profile_id,
        )

    cost = round(float(done.cost_usd or 0.0), 6)
    if isinstance(done, model_call.CallFailed):
        reason = done.reason or done.failure.value
        return TurnResult(
            content=f"[Turn failed ({done.failure.value}): {reason}]",
            cost_usd=cost,
            record_id=done.record_id,
            status="failed",
            error=reason,
            profile_id=request.profile_id,
        )
    text = str(done.value or "").strip()
    if not text:
        return TurnResult(
            content="[Turn failed: empty model response]",
            cost_usd=cost,
            record_id=done.record_id,
            status="failed",
            error="empty model response",
            profile_id=request.profile_id,
        )
    return TurnResult(
        content=text,
        cost_usd=cost,
        record_id=done.record_id,
        status="completed",
        profile_id=request.profile_id,
    )


async def _execute_turn(
    request: TurnRequest,
    *,
    runtime_root: Path | None,
    claude_bin: str,
    turn_runner: TurnRunner | None,
) -> TurnResult:
    try:
        if turn_runner is not None:
            result = await turn_runner(request)
            if not isinstance(result, TurnResult):
                raise TypeError("turn_runner must return TurnResult")
            return result
        return await _run_model_turn(request, runtime_root=runtime_root, claude_bin=claude_bin)
    except Exception as exc:
        logger.warning("brainstorm turn failed for room=%s seat=%s: %s", request.room_id, request.seat_id, exc, exc_info=True)
        return TurnResult(
            content=f"[Turn failed: {exc}]",
            cost_usd=0.0,
            record_id=None,
            status="failed",
            error=str(exc),
            profile_id=request.profile_id,
        )


def _seat_lookup(room: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(seat["seat_id"]): dict(seat) for seat in room.get("seats", [])}


def _round1_prompt(room: Mapping[str, Any], seat: Mapping[str, Any]) -> str:
    """Blind Round 1 prompt: strictly exposes ONLY topic + this seat's optional lens."""
    parts = [
        f"# Brainstorm Topic: {room['title']}",
        "",
        str(room["topic"]),
    ]
    lens = str(seat.get("lens") or "").strip()
    if lens:
        parts.extend(["", f"## Your Assigned Lens ({seat['label']})", lens])
    parts.extend([
        "",
        "## Instructions",
        "Provide an independent proposal (this is a blind round — do not assume what others might suggest).",
        "Be concrete about architecture/approach, key trade-offs, risks, and minimal verification steps.",
    ])
    return "\n".join(parts)


def _critique_prompt(
    room: Mapping[str, Any],
    seat: Mapping[str, Any],
    round1_messages: Sequence[Mapping[str, Any]],
) -> str:
    seats_by_id = _seat_lookup(room)
    lines = [
        f"# Brainstorm Topic: {room['title']}",
        "",
        str(room["topic"]),
        "",
        "## Round 1 Proposals (All Seats)",
    ]
    for msg in round1_messages:
        sid = str(msg.get("seat_id") or "")
        label = seats_by_id.get(sid, {}).get("label") or sid or "Seat"
        lines.extend([
            "",
            f"### {label} (@{sid})",
            str(msg.get("content") or ""),
        ])
    lens = str(seat.get("lens") or "").strip()
    lines.extend([
        "",
        f"## Your Cross-Critique Task ({seat['label']} / @{seat['seat_id']})",
    ])
    if lens:
        lines.append(f"Perspective lens: {lens}")
    lines.append(
        "Review all Round 1 proposals concisely: identify blind spots, questionable assumptions, "
        "agreements, and concrete trade-offs. Recommend what should be adopted or revised."
    )
    return "\n".join(lines)


def _followup_prompt(
    room: Mapping[str, Any],
    seat: Mapping[str, Any],
    history: Sequence[Mapping[str, Any]],
    question: str,
) -> str:
    seats_by_id = _seat_lookup(room)
    lines = [
        f"# Brainstorm Topic: {room['title']}",
        "",
        str(room["topic"]),
        "",
        "## Prior Discussion",
    ]
    for msg in history:
        kind = msg.get("author_kind")
        if kind == "operator":
            speaker = "Operator"
        elif kind == "moderator":
            speaker = "Moderator"
        else:
            sid = str(msg.get("seat_id") or "")
            label = seats_by_id.get(sid, {}).get("label") or sid or "Seat"
            speaker = f"{label} (@{sid})"
        lines.extend([
            "",
            f"### [Round {msg.get('round_no', 1)}] {speaker}",
            str(msg.get("content") or ""),
        ])
    lens = str(seat.get("lens") or "").strip()
    lines.extend([
        "",
        f"## Operator Follow-up Directed to {seat['label']} (@{seat['seat_id']})",
        question,
    ])
    if lens:
        lines.extend(["", f"Perspective lens: {lens}"])
    lines.extend([
        "",
        "Answer the operator's follow-up directly and concisely, updating your recommendation if warranted.",
    ])
    return "\n".join(lines)


def _moderator_prompt(room: Mapping[str, Any], messages: Sequence[Mapping[str, Any]]) -> str:
    seats_by_id = _seat_lookup(room)
    lines = [
        f"# Brainstorm Room: {room['title']}",
        "",
        "## Topic",
        str(room["topic"]),
        "",
        "## Seat Roster",
    ]
    for seat in room.get("seats", []):
        lens_suffix = f" — lens: {seat['lens']}" if seat.get("lens") else ""
        lines.append(f"- @{seat['seat_id']} ({seat['label']}, profile={seat['profile_id']}){lens_suffix}")
    lines.extend(["", "## Full Discussion Transcript"])
    for msg in messages:
        if msg.get("status") != "completed":
            continue
        kind = msg.get("author_kind")
        if kind == "operator":
            speaker = "Operator"
        elif kind == "moderator":
            speaker = "Moderator"
        else:
            sid = str(msg.get("seat_id") or "")
            label = seats_by_id.get(sid, {}).get("label") or sid or "Seat"
            tag = "blind" if msg.get("blind") else f"hop={msg.get('hop', 0)}"
            speaker = f"{label} (@{sid}, {tag})"
        lines.extend([
            "",
            f"### [Round {msg.get('round_no', 1)}] {speaker}",
            str(msg.get("content") or ""),
        ])
    lines.extend([
        "",
        "## Required Output Format",
        "Produce structured Markdown with these exact four level-2 headings:",
        "## 共识结论",
        "## 核心分歧与取舍",
        "## 推荐方案",
        "## 风险与验收项",
    ])
    return "\n".join(lines)


def parse_target_seats(
    room: Mapping[str, Any],
    question: str,
    target_seat_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Resolve targeted seats from explicit ``target_seat_ids`` or ``@mention`` tokens."""
    seats = [dict(seat) for seat in room.get("seats", [])]
    by_id_ci = {str(seat["seat_id"]).casefold(): seat for seat in seats}
    by_label_ci = {str(seat["label"]).casefold(): seat for seat in seats}

    if target_seat_ids is not None and len(target_seat_ids) > 0:
        selected: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in target_seat_ids:
            token = str(raw or "").strip().lstrip("@").casefold()
            if token == "all":
                return seats
            seat = by_id_ci.get(token) or by_label_ci.get(token)
            if seat is None:
                raise OpError(ErrorCode.INVALID, f"unknown target seat {raw!r}", field="target_seat_ids")
            if seat["seat_id"] not in seen:
                seen.add(seat["seat_id"])
                selected.append(seat)
        return selected

    mentions = _MENTION_RE.findall(question or "")
    if mentions:
        if any(token.casefold() == "all" for token in mentions):
            return seats
        matched: list[dict[str, Any]] = []
        seen = set()
        for token in mentions:
            key = token.casefold()
            seat = by_id_ci.get(key) or by_label_ci.get(key)
            if seat is not None and seat["seat_id"] not in seen:
                seen.add(seat["seat_id"])
                matched.append(seat)
        if matched:
            return matched

    return seats


# --- Public Service API ---


async def create_room(
    *,
    title: Any,
    topic: Any,
    seats: Any,
    project_id: Any = None,
    moderator_profile_id: Any = None,
    max_hops: Any = DEFAULT_MAX_HOPS,
    budget_cap_usd: Any = DEFAULT_BUDGET_CAP_USD,
) -> dict[str, Any]:
    if not isinstance(title, str) or not title.strip():
        raise OpError(ErrorCode.INVALID, "title is required", field="title")
    clean_title = " ".join(title.split())
    if len(clean_title) > MAX_TITLE_CHARS:
        raise OpError(ErrorCode.INVALID, f"title must be at most {MAX_TITLE_CHARS} characters", field="title")

    if not isinstance(topic, str) or not topic.strip():
        raise OpError(ErrorCode.INVALID, "topic is required", field="topic")
    clean_topic = topic.strip()
    if len(clean_topic) > MAX_TOPIC_CHARS:
        raise OpError(ErrorCode.INVALID, f"topic must be at most {MAX_TOPIC_CHARS} characters", field="topic")

    if isinstance(max_hops, bool) or not isinstance(max_hops, int) or not (MIN_HOPS <= max_hops <= MAX_HOPS):
        raise OpError(
            ErrorCode.INVALID,
            f"max_hops must be an integer between {MIN_HOPS} and {MAX_HOPS}",
            field="max_hops",
        )

    if isinstance(budget_cap_usd, bool) or not isinstance(budget_cap_usd, (int, float)):
        raise OpError(ErrorCode.INVALID, "budget_cap_usd must be a number", field="budget_cap_usd")
    cap = round(float(budget_cap_usd), 6)
    if not (MIN_BUDGET_USD <= cap <= MAX_BUDGET_USD):
        raise OpError(
            ErrorCode.INVALID,
            f"budget_cap_usd must be between {MIN_BUDGET_USD:.2f} and {MAX_BUDGET_USD:.2f}",
            field="budget_cap_usd",
        )

    clean_project_id: str | None = None
    if project_id is not None and str(project_id).strip():
        clean_project_id = str(project_id).strip()
        project = await db_projects.get_project(clean_project_id)
        if project is None:
            raise OpError(ErrorCode.NOT_FOUND, f"project {clean_project_id!r} not found", field="project_id")

    normalized_seats = await _normalize_seats(seats)

    clean_moderator: str | None = None
    if moderator_profile_id is not None and str(moderator_profile_id).strip():
        clean_moderator = await _validate_profile_id(moderator_profile_id, field="moderator_profile_id")

    room = await db_rooms.create_room(
        title=clean_title,
        topic=clean_topic,
        seats=normalized_seats,
        project_id=clean_project_id,
        moderator_profile_id=clean_moderator,
        max_hops=max_hops,
        budget_cap_usd=cap,
    )
    return {
        "room": room,
        "messages": [],
        "current_hop": 0,
        "remaining_budget_usd": _remaining_budget(room),
    }


async def list_rooms(
    *,
    project_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    clean_project = project_id.strip() if isinstance(project_id, str) and project_id.strip() else None
    clean_status = status.strip() if isinstance(status, str) and status.strip() else None
    if clean_status is not None and clean_status not in db_rooms.VALID_ROOM_STATUSES:
        raise OpError(ErrorCode.INVALID, f"invalid room status {clean_status!r}", field="status")
    rooms = await db_rooms.list_rooms(project_id=clean_project, status=clean_status, limit=limit)
    return {"rooms": rooms}


async def get_room(room_id: str) -> dict[str, Any]:
    if not isinstance(room_id, str) or not room_id.strip():
        raise OpError(ErrorCode.INVALID, "room_id is required", field="room_id")
    room = await db_rooms.get_room(room_id.strip())
    if room is None:
        raise OpError(ErrorCode.NOT_FOUND, f"brainstorm room {room_id!r} not found")
    messages = await db_rooms.list_messages(room["room_id"])
    return {
        "room": room,
        "messages": messages,
        "current_hop": _current_hop(messages),
        "remaining_budget_usd": _remaining_budget(room),
    }


async def _require_room(room_id: str) -> dict[str, Any]:
    if not isinstance(room_id, str) or not room_id.strip():
        raise OpError(ErrorCode.INVALID, "room_id is required", field="room_id")
    room = await db_rooms.get_room(room_id.strip())
    if room is None:
        raise OpError(ErrorCode.NOT_FOUND, f"brainstorm room {room_id!r} not found")
    return room


async def run_round1(
    room_id: str,
    *,
    runtime_root: Path | None = None,
    claude_bin: str = "claude",
    turn_runner: TurnRunner | None = None,
) -> dict[str, Any]:
    """Run blind parallel Round 1 proposals across all configured seats."""
    room = await _require_room(room_id)
    remaining = _check_budget_available(room)
    seats = list(room["seats"])
    per_seat_budget = round(remaining / max(1, len(seats)), 6)

    requests = [
        TurnRequest(
            room_id=room["room_id"],
            role_kind="seat",
            seat_id=seat["seat_id"],
            seat_label=seat["label"],
            profile_id=seat["profile_id"],
            system_prompt=_SEAT_SYSTEM_BASE,
            prompt=_round1_prompt(room, seat),
            budget_usd=per_seat_budget,
            round_no=1,
            hop=0,
            blind=True,
        )
        for seat in seats
    ]

    results = await asyncio.gather(*(
        _execute_turn(req, runtime_root=runtime_root, claude_bin=claude_bin, turn_runner=turn_runner)
        for req in requests
    ))

    new_messages: list[dict[str, Any]] = []
    spent_delta = 0.0
    for req, res in zip(requests, results):
        cost = round(max(0.0, float(res.cost_usd or 0.0)), 6)
        spent_delta += cost
        msg = await db_rooms.add_message(
            room_id=room["room_id"],
            round_no=1,
            author_kind="seat",
            seat_id=req.seat_id,
            profile_id=res.profile_id or req.profile_id,
            hop=0,
            blind=True,
            content=res.content,
            cost_usd=cost,
            record_id=res.record_id,
            status=res.status if res.status in db_rooms.VALID_MESSAGE_STATUSES else "failed",
        )
        new_messages.append(msg)

    updated = await db_rooms.update_room(
        room["room_id"],
        status="round1_ready",
        spent_usd_delta=round(spent_delta, 6),
    )
    all_messages = await db_rooms.list_messages(room["room_id"])
    final_room = updated or room
    return {
        "room": final_room,
        "messages": all_messages,
        "new_messages": new_messages,
        "current_hop": _current_hop(all_messages),
        "remaining_budget_usd": _remaining_budget(final_room),
    }


async def run_critique(
    room_id: str,
    *,
    runtime_root: Path | None = None,
    claude_bin: str = "claude",
    turn_runner: TurnRunner | None = None,
) -> dict[str, Any]:
    """Run parallel Round 2 cross-critique where every seat reads all Round 1 proposals."""
    room = await _require_room(room_id)
    existing = await db_rooms.list_messages(room["room_id"])
    round1_ok = [
        m for m in existing
        if int(m.get("round_no", 0)) == 1 and m.get("author_kind") == "seat" and m.get("status") == "completed"
    ]
    if not round1_ok:
        raise OpError(
            ErrorCode.CONFLICT,
            "run_round1 must complete at least one proposal before cross-critique",
            details={"reason": "round1_required"},
        )

    remaining = _check_budget_available(room)
    seats = list(room["seats"])
    per_seat_budget = round(remaining / max(1, len(seats)), 6)

    requests = [
        TurnRequest(
            room_id=room["room_id"],
            role_kind="seat",
            seat_id=seat["seat_id"],
            seat_label=seat["label"],
            profile_id=seat["profile_id"],
            system_prompt=_SEAT_SYSTEM_BASE,
            prompt=_critique_prompt(room, seat, round1_ok),
            budget_usd=per_seat_budget,
            round_no=2,
            hop=0,
            blind=False,
        )
        for seat in seats
    ]

    results = await asyncio.gather(*(
        _execute_turn(req, runtime_root=runtime_root, claude_bin=claude_bin, turn_runner=turn_runner)
        for req in requests
    ))

    new_messages: list[dict[str, Any]] = []
    spent_delta = 0.0
    for req, res in zip(requests, results):
        cost = round(max(0.0, float(res.cost_usd or 0.0)), 6)
        spent_delta += cost
        msg = await db_rooms.add_message(
            room_id=room["room_id"],
            round_no=2,
            author_kind="seat",
            seat_id=req.seat_id,
            profile_id=res.profile_id or req.profile_id,
            hop=0,
            blind=False,
            content=res.content,
            cost_usd=cost,
            record_id=res.record_id,
            status=res.status if res.status in db_rooms.VALID_MESSAGE_STATUSES else "failed",
        )
        new_messages.append(msg)

    updated = await db_rooms.update_room(
        room["room_id"],
        status="critiqued",
        spent_usd_delta=round(spent_delta, 6),
    )
    all_messages = await db_rooms.list_messages(room["room_id"])
    final_room = updated or room
    return {
        "room": final_room,
        "messages": all_messages,
        "new_messages": new_messages,
        "current_hop": _current_hop(all_messages),
        "remaining_budget_usd": _remaining_budget(final_room),
    }


async def ask_room(
    room_id: str,
    question: Any,
    *,
    target_seat_ids: Sequence[str] | None = None,
    runtime_root: Path | None = None,
    claude_bin: str = "claude",
    turn_runner: TurnRunner | None = None,
) -> dict[str, Any]:
    """Targeted ``@seat`` or ``@all`` follow-up bounded by ``max_hops`` and budget cap."""
    room = await _require_room(room_id)
    if not isinstance(question, str) or not question.strip():
        raise OpError(ErrorCode.INVALID, "question is required", field="question")
    clean_question = question.strip()
    if len(clean_question) > MAX_QUESTION_CHARS:
        raise OpError(
            ErrorCode.INVALID,
            f"question must be at most {MAX_QUESTION_CHARS} characters",
            field="question",
        )

    existing = await db_rooms.list_messages(room["room_id"])
    cur_hop = _current_hop(existing)
    next_hop = cur_hop + 1
    max_hops = int(room.get("max_hops", DEFAULT_MAX_HOPS))
    if next_hop > max_hops:
        raise OpError(
            ErrorCode.CONFLICT,
            f"hop_limit_reached: room allows at most {max_hops} follow-up hops (current: {cur_hop})",
            details={
                "reason": "hop_limit_reached",
                "current_hop": cur_hop,
                "max_hops": max_hops,
            },
        )

    remaining = _check_budget_available(room)
    targets = parse_target_seats(room, clean_question, target_seat_ids)
    round_no = _next_round_no(existing, minimum=3)
    per_seat_budget = round(remaining / max(1, len(targets)), 6)

    operator_msg = await db_rooms.add_message(
        room_id=room["room_id"],
        round_no=round_no,
        author_kind="operator",
        seat_id=None,
        profile_id=None,
        hop=next_hop,
        blind=False,
        content=clean_question,
        cost_usd=0.0,
        record_id=None,
        status="completed",
    )

    completed_history = [m for m in existing if m.get("status") == "completed"]
    requests = [
        TurnRequest(
            room_id=room["room_id"],
            role_kind="seat",
            seat_id=seat["seat_id"],
            seat_label=seat["label"],
            profile_id=seat["profile_id"],
            system_prompt=_SEAT_SYSTEM_BASE,
            prompt=_followup_prompt(room, seat, completed_history, clean_question),
            budget_usd=per_seat_budget,
            round_no=round_no,
            hop=next_hop,
            blind=False,
        )
        for seat in targets
    ]

    results = await asyncio.gather(*(
        _execute_turn(req, runtime_root=runtime_root, claude_bin=claude_bin, turn_runner=turn_runner)
        for req in requests
    ))

    new_messages: list[dict[str, Any]] = [operator_msg]
    spent_delta = 0.0
    for req, res in zip(requests, results):
        cost = round(max(0.0, float(res.cost_usd or 0.0)), 6)
        spent_delta += cost
        msg = await db_rooms.add_message(
            room_id=room["room_id"],
            round_no=round_no,
            author_kind="seat",
            seat_id=req.seat_id,
            profile_id=res.profile_id or req.profile_id,
            hop=next_hop,
            blind=False,
            content=res.content,
            cost_usd=cost,
            record_id=res.record_id,
            status=res.status if res.status in db_rooms.VALID_MESSAGE_STATUSES else "failed",
        )
        new_messages.append(msg)

    updated = await db_rooms.update_room(
        room["room_id"],
        status="discussing",
        spent_usd_delta=round(spent_delta, 6),
    )
    all_messages = await db_rooms.list_messages(room["room_id"])
    final_room = updated or room
    return {
        "room": final_room,
        "messages": all_messages,
        "new_messages": new_messages,
        "targeted_seat_ids": [seat["seat_id"] for seat in targets],
        "hop": next_hop,
        "current_hop": _current_hop(all_messages),
        "remaining_budget_usd": _remaining_budget(final_room),
    }


def _ensure_consensus_sections(text: str) -> str:
    body = text.strip()
    required = ("## 共识结论", "## 核心分歧与取舍", "## 推荐方案", "## 风险与验收项")
    if all(heading in body for heading in required):
        return body
    missing = [heading for heading in required if heading not in body]
    suffix = "\n\n".join(f"{heading}\n\n（详见上方综合分析）" for heading in missing)
    return f"{body}\n\n{suffix}" if body else suffix


async def synthesize(
    room_id: str,
    *,
    moderator_profile_id: str | None = None,
    runtime_root: Path | None = None,
    claude_bin: str = "claude",
    turn_runner: TurnRunner | None = None,
) -> dict[str, Any]:
    """Run Moderator consensus/disagreement synthesis and store structured Markdown."""
    room = await _require_room(room_id)
    existing = await db_rooms.list_messages(room["room_id"])
    completed_seats = [
        m for m in existing if m.get("author_kind") == "seat" and m.get("status") == "completed"
    ]
    if not completed_seats:
        raise OpError(
            ErrorCode.CONFLICT,
            "at least one completed seat proposal is required before synthesis",
            details={"reason": "proposals_required"},
        )

    remaining = _check_budget_available(room)
    if moderator_profile_id is not None and str(moderator_profile_id).strip():
        effective_mod_profile = await _validate_profile_id(moderator_profile_id, field="moderator_profile_id")
    elif room.get("moderator_profile_id"):
        effective_mod_profile = str(room["moderator_profile_id"])
    else:
        effective_mod_profile = await _default_moderator_profile_id()

    round_no = _next_round_no(existing, minimum=2)
    req = TurnRequest(
        room_id=room["room_id"],
        role_kind="moderator",
        seat_id=None,
        seat_label="Moderator",
        profile_id=effective_mod_profile,
        system_prompt=_MODERATOR_SYSTEM_BASE,
        prompt=_moderator_prompt(room, existing),
        budget_usd=remaining,
        round_no=round_no,
        hop=0,
        blind=False,
    )
    res = await _execute_turn(req, runtime_root=runtime_root, claude_bin=claude_bin, turn_runner=turn_runner)
    cost = round(max(0.0, float(res.cost_usd or 0.0)), 6)
    status = res.status if res.status in db_rooms.VALID_MESSAGE_STATUSES else "failed"
    consensus = _ensure_consensus_sections(res.content) if status == "completed" else room.get("consensus_markdown", "")

    mod_msg = await db_rooms.add_message(
        room_id=room["room_id"],
        round_no=round_no,
        author_kind="moderator",
        seat_id=None,
        profile_id=res.profile_id or effective_mod_profile,
        hop=0,
        blind=False,
        content=consensus if status == "completed" else res.content,
        cost_usd=cost,
        record_id=res.record_id,
        status=status,
    )
    update_kwargs: dict[str, Any] = {
        "spent_usd_delta": cost,
        "moderator_profile_id": effective_mod_profile,
    }
    if status == "completed":
        update_kwargs["consensus_markdown"] = consensus
        update_kwargs["status"] = "completed"
    updated = await db_rooms.update_room(room["room_id"], **update_kwargs)
    all_messages = await db_rooms.list_messages(room["room_id"])
    final_room = updated or room
    return {
        "room": final_room,
        "message": mod_msg,
        "consensus_markdown": final_room.get("consensus_markdown", ""),
        "messages": all_messages,
        "current_hop": _current_hop(all_messages),
        "remaining_budget_usd": _remaining_budget(final_room),
    }


def _safe_erd_filename(room: Mapping[str, Any], filename: str | None) -> str:
    if filename is not None and str(filename).strip():
        raw = str(filename).strip()
        if "\x00" in raw or "/" in raw or "\\" in raw or ".." in raw:
            raise OpError(
                ErrorCode.INVALID,
                "filename must be a plain relative file name without path separators or '..'",
                field="filename",
            )
        if Path(raw).is_absolute() or raw in (".", "..") or raw.startswith("."):
            raise OpError(
                ErrorCode.INVALID,
                "filename must not be absolute or hidden",
                field="filename",
            )
        stem = raw[:-3] if raw.lower().endswith(".md") else raw
        cleaned = _SLUG_RE.sub("-", stem).strip("-_")[:80]
        if not cleaned:
            raise OpError(ErrorCode.INVALID, "filename contains no valid slug characters", field="filename")
        return f"{cleaned}.md"

    title_slug = _SLUG_RE.sub("-", str(room.get("title") or "")).strip("-_").lower()[:50]
    suffix = str(room.get("room_id") or "room")[-6:].lower()
    base = title_slug or "brainstorm-erd"
    return f"{base}-{suffix}.md"


def _compile_summary_from_messages(room: Mapping[str, Any], messages: Sequence[Mapping[str, Any]]) -> str:
    seats_by_id = _seat_lookup(room)
    lines = [
        "## 讨论摘要",
        "",
        str(room.get("topic") or ""),
    ]
    for msg in messages:
        if msg.get("status") != "completed" or msg.get("author_kind") == "operator":
            continue
        sid = str(msg.get("seat_id") or "")
        label = "Moderator" if msg.get("author_kind") == "moderator" else (seats_by_id.get(sid, {}).get("label") or sid)
        lines.extend([
            "",
            f"### [Round {msg.get('round_no', 1)}] {label}",
            str(msg.get("content") or ""),
        ])
    return "\n".join(lines).strip()


def _render_erd_markdown(room: Mapping[str, Any], messages: Sequence[Mapping[str, Any]]) -> str:
    seats_lines = []
    for seat in room.get("seats", []):
        lens_part = f"（视角：{seat['lens']}）" if seat.get("lens") else ""
        seats_lines.append(f"- **{seat['label']}** (`@{seat['seat_id']}`, profile: `{seat['profile_id']}`){lens_part}")
    consensus = str(room.get("consensus_markdown") or "").strip()
    body = consensus if consensus else _compile_summary_from_messages(room, messages)
    sections = [
        f"# ERD: {room['title']}",
        "",
        f"- **Brainstorm Room**: `{room['room_id']}`",
        f"- **Status**: `{room['status']}`",
        f"- **Budget**: `${float(room.get('spent_usd', 0.0)):.4f} / ${float(room.get('budget_cap_usd', 0.0)):.2f}` USD",
        "",
        "## 议题背景",
        "",
        str(room["topic"]),
        "",
        "## 参会席位",
        "",
        *seats_lines,
        "",
        body,
        "",
    ]
    return "\n".join(sections)


def _write_confined_erd(work_dir: str, safe_name: str, markdown: str) -> str:
    raw_root = Path(work_dir)
    if not raw_root.exists() or not raw_root.is_dir():
        raise OpError(ErrorCode.INVALID, "project work_dir does not exist on disk", field="project_id")
    work_root = raw_root.resolve(strict=True)
    docs_dir = work_root / "docs"
    if docs_dir.is_symlink():
        raise OpError(ErrorCode.INVALID, "refusing to export ERD through a symlinked docs directory", field="filename")
    if docs_dir.exists() and not docs_dir.is_dir():
        raise OpError(ErrorCode.INVALID, "project docs path exists and is not a directory", field="filename")
    docs_dir.mkdir(exist_ok=True)
    docs_root = docs_dir.resolve(strict=True)
    if not docs_root.is_relative_to(work_root):
        raise OpError(ErrorCode.INVALID, "project docs directory escapes work_dir", field="filename")

    target = docs_root / safe_name
    if target.is_symlink():
        raise OpError(ErrorCode.INVALID, "refusing to overwrite a symlink target", field="filename")
    target_resolved = target.resolve(strict=False)
    if not target_resolved.is_relative_to(docs_root) or target_resolved == docs_root:
        raise OpError(ErrorCode.INVALID, "target path escapes project docs directory", field="filename")

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(docs_root),
            prefix=".brainstorm-erd-",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(markdown)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_resolved)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return str(target_resolved)


async def export_erd(room_id: str, *, filename: str | None = None) -> dict[str, Any]:
    """Generate clean ERD Markdown; atomically save to ``<work_dir>/docs/<safe_slug>.md`` when bound to a project."""
    room = await _require_room(room_id)
    messages = await db_rooms.list_messages(room["room_id"])
    safe_name = _safe_erd_filename(room, filename)
    markdown = _render_erd_markdown(room, messages)

    saved_path: str | None = None
    if room.get("project_id"):
        project = await db_projects.get_project(room["project_id"])
        work_dir = str((project or {}).get("work_dir") or "").strip()
        if work_dir:
            saved_path = await asyncio.to_thread(_write_confined_erd, work_dir, safe_name, markdown)

    return {
        "room_id": room["room_id"],
        "filename": safe_name,
        "markdown": markdown,
        "saved_path": saved_path,
    }


async def convert_to_task(
    room_id: str,
    *,
    project_id: str | None = None,
    title: str | None = None,
    start: bool = False,
    client_id: str | None = None,
    initiator: str = "operator",
) -> dict[str, Any]:
    """Convert a brainstorm room's consensus (or discussion summary) into a governed Looper task."""
    room = await _require_room(room_id)
    target_project_id = (project_id or "").strip() or (room.get("project_id") or "").strip()
    if not target_project_id:
        raise OpError(
            ErrorCode.INVALID,
            "project_id is required to convert a brainstorm room to a task",
            field="project_id",
        )
    project = await db_projects.get_project(target_project_id)
    if project is None:
        raise OpError(ErrorCode.NOT_FOUND, f"project {target_project_id!r} not found", field="project_id")

    clean_title = " ".join(str(title or "").split()) or room["title"]
    if len(clean_title) > MAX_TITLE_CHARS:
        raise OpError(ErrorCode.INVALID, f"title must be at most {MAX_TITLE_CHARS} characters", field="title")

    messages = await db_rooms.list_messages(room["room_id"])
    consensus = str(room.get("consensus_markdown") or "").strip()
    body = consensus if consensus else _compile_summary_from_messages(room, messages)
    requirement = (
        f"# {clean_title}\n\n"
        f"Source Brainstorm Room: `{room['room_id']}`\n\n"
        f"## Topic\n\n{room['topic']}\n\n"
        f"{body}"
    ).strip()[:MAX_REQUIREMENT_CHARS]

    task_data: dict[str, Any] = {
        "project_id": target_project_id,
        "title": clean_title,
        "requirement": requirement,
        "config": {
            "brainstorm_room": {
                "room_id": room["room_id"],
                "title": room["title"],
                "seat_count": len(room.get("seats", [])),
            }
        },
    }
    try:
        created = await projects.create_task_core(
            task_data,
            draft=not bool(start),
            task_fields={
                "manager_id": "manager",
                "client_id": client_id,
                "initiator": initiator,
            },
        )
    except projects.RequestError as exc:
        code = {
            projects.HTTP_404: ErrorCode.NOT_FOUND,
            projects.HTTP_409: ErrorCode.CONFLICT,
        }.get(exc.status, ErrorCode.INVALID)
        raise OpError(code, str(exc)) from None

    updated = await db_rooms.update_room(
        room["room_id"],
        converted_task_id=created["task_id"],
    )
    return {
        "room": updated or room,
        "task_id": created["task_id"],
        "status": created["status"],
        "project_id": created["project_id"],
        "title": clean_title,
        "created_at": created["created_at"],
    }
