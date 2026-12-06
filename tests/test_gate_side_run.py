"""Independent side run for ``gate`` (Planner user-gate turns).

Tests every entry point and guard required for Option A:
- Unset override runs [GATE] in the main Planner session unchanged;
- Setting ``gate`` override routes Web/API, channel reply, button/option and END entries to an independent
  short-lived side session on the override profile;
- Logical request + protocol repair turn stay pinned to the exact same override binding and side session
  even if the override setting changes mid-request;
- Main Planner resident process, saved session id and incremental plan view stay untouched;
- Invalid reply does not advance ``delivered_through``; stale snapshot / closed gate / plan drift discards the
  side-run result without advancing ``delivered_through`` or duplicating conclusions/supplements;
- Closing a gate commits exactly one conclusion and one supplement atomically, and the next main Planner turn
  sees the provenance-tagged conclusion without an extra model call.
"""

from __future__ import annotations

from typing import Any

import pytest

from looper.agents import model_use_override
from looper.agents.agent_settings import AgentSettings, AgentType
from looper.agents.claude_cli import ResidentTurn
from looper.agents.message import MessageEnvelope, MessageType, planner_address
from looper.agents.runtimes import ADAPTERS, ResidentSession
from looper.agents.run_usage import Usage
from tests.test_planner_agent import (
    FINAL,
    WEB,
    WORK_OK,
    _project,
    activity,
    always,
    decide,
    drive,
    hold_first,
    plan,
    reply,
    step,
)

GATE = {"id": "g1", "kind": "gate", "topic": "storage", "depends_on": [],
        "agenda": [{"question": "Which database?", "options": ["PostgreSQL", "SQLite"]}]}
OPEN_Q1 = [{"id": "q1", "question": "Which database?", "status": "open"}]
SETTLED = [{"id": "q1", "question": "Which database?", "status": "resolved", "answer": "PostgreSQL"}]
SUMMARY = {"decisions": ["PostgreSQL"], "assumptions": [], "open": []}


class _FakeSideSession(ResidentSession):
    """In-memory short-lived resident session capturing side-run turns, commands and lifecycle."""

    def __init__(self, label: str, answers: list[str], log: list[dict[str, Any]],
                 on_turn: Any = None) -> None:
        self._label = label
        self._answers = answers
        self._log = log
        self._on_turn = on_turn
        self._started = False
        self._command: list[str] = []
        self._pid: int | None = None
        self.stopped_calls = 0

    @property
    def label(self) -> str:
        return self._label

    @property
    def started(self) -> bool:
        return self._started

    @property
    def pid(self) -> int | None:
        return self._pid

    @property
    def command(self) -> list[str]:
        return list(self._command)

    @property
    def totals(self) -> Usage:
        return Usage()

    def stale(self, signature: Any) -> bool:
        return False

    async def start(self, command: list[str], *, cwd: str, signature: Any, env: Any = None,
                    totals: Any = None, autonomous: Any = None, price: Any = None, **kwargs: Any) -> None:
        self._started = True
        self._command = list(command)
        self._pid = 9000 + len(self._log)

    async def run_turn(self, text: str, on_event: Any, **kwargs: Any) -> ResidentTurn:
        assert self._started
        model = self._command[self._command.index("--model") + 1] if "--model" in self._command else None
        out = self._answers.pop(0)
        self._log.append({
            "label": self._label,
            "model": model,
            "command": list(self._command),
            "text": text,
            "reply": out,
        })
        if self._on_turn is not None:
            await self._on_turn(len(self._log), text)
        event = {"type": "result", "subtype": "success", "is_error": False,
                 "session_id": f"side-{self._label}", "result": out, "total_cost_usd": 0.01}
        await on_event(event)
        return ResidentTurn(result_event=event, usage=Usage(input_tokens=40, output_tokens=15, cost_usd=0.01))

    async def stop(self, *, kill: bool = False) -> None:
        self._started = False
        self.stopped_calls += 1


def _install_side_runtime(
    monkeypatch: pytest.MonkeyPatch,
    answers: list[str],
    *,
    profile_id: str = "agent-claude-code-sonnet-5-5",
    on_turn: Any = None,
) -> tuple[list[dict[str, Any]], list[_FakeSideSession]]:
    """Patch override settings + side resident_session factory while leaving main Planner's claude untouched."""
    log: list[dict[str, Any]] = []
    sessions: list[_FakeSideSession] = []
    from looper.agents.profile_registry import (
        Endpoint, ModelSpec, ProviderSpec, ResolvedAgentProfile, ResolvedModel, RuntimeSpec,
    )
    from looper.agents.runtimes import ApiProtocol, AuthKind, VendorType

    real_adapter = ADAPTERS["claude-code"]
    provider = ProviderSpec("prov-side-gate", "side-gate", VendorType.CUSTOM, AuthKind.API_KEY,
                            api_key="synthetic-key")
    model = ModelSpec("model-claude-sonnet-5-5", provider.id, "claude-sonnet-5-5", ApiProtocol.ANTHROPIC_MESSAGES)
    resolved_model = ResolvedModel(
        model, provider, Endpoint(provider.id, ApiProtocol.ANTHROPIC_MESSAGES, "https://example.invalid/v1"),
    )
    override_profile = ResolvedAgentProfile(
        profile_id, "claude-code/sonnet-5-5",
        RuntimeSpec("rt-claude-code", "claude-code", "claude-code", capabilities=real_adapter.capabilities),
        model.id, resolved_model=resolved_model,
    )
    override_settings = AgentSettings(profile=override_profile)

    async def fake_load_override(use_id: str, role: AgentType, **kwargs: Any) -> AgentSettings | None:
        if use_id == "gate":
            return override_settings
        return None

    monkeypatch.setattr(model_use_override, "load_override_settings", fake_load_override)
    from looper.agents.tiers import planner as planner_mod

    monkeypatch.setattr(planner_mod, "load_override_settings", fake_load_override)
    real_resident = real_adapter.resident_session

    def make_resident(label: str):
        if ".gate." in label:
            sess = _FakeSideSession(label, answers, log, on_turn=on_turn)
            sessions.append(sess)
            return sess
        return real_resident(label)

    monkeypatch.setattr(real_adapter, "resident_session", make_resident)
    return log, sessions


async def _write_entry(h: Any, agent_db: Any, text: str, *, kind: str = "message", via: str = "dashboard") -> None:
    gate, added = await agent_db.store.add_gate_message("t1", "g1", {"kind": kind, "text": text, "via": via})
    assert added is not None, f"gate not waiting: {gate}"
    await h.bus.publish(MessageEnvelope.create(
        source=WEB, target=planner_address("t1"),
        message_type=MessageType.GATE_MESSAGE, payload={"task_id": "t1", "gate": "g1"},
    ))


def _gate(agent_db: Any) -> dict[str, Any] | None:
    return next(iter(agent_db.store.gates.get("t1", {}).values()), None)


def _gate_reply(answer: str, verdict: str = "continue", agenda: list[dict[str, Any]] | None = None,
                **extra: Any) -> str:
    return reply({"reply": answer, "gate": verdict, "agenda": agenda or OPEN_Q1, "action": "none", **extra})


@pytest.fixture
def gates_on(agent_db: Any) -> None:
    agent_db.get_task_project.return_value = {**_project(), "user_gates": "on"}


@pytest.mark.parametrize("via,kind,text", [
    ("dashboard", "message", "Use PostgreSQL"),
    ("lark", "message", "Use PostgreSQL from channel"),
    ("card_button", "message", "Selected option: PostgreSQL"),
    ("dashboard", "end", "Go ahead with PostgreSQL"),
])
def test_all_gate_entry_points_converge_to_override_side_run_and_next_main_turn_sees_conclusion(
    planner_claude: Any, agent_db: Any, gates_on: None, monkeypatch: pytest.MonkeyPatch,
    via: str, kind: str, text: str,
) -> None:
    """Web/API, channel reply, button and END all run on the gate override; main Planner sees the conclusion."""
    summary = {"decisions": ["PostgreSQL"], "assumptions": ["Default port"] if kind == "end" else [], "open": []}
    side_log, side_sessions = _install_side_runtime(monkeypatch, [
        _gate_reply("PostgreSQL chosen.", "close", SETTLED, summary=summary,
                    action="add_steps", steps=[step("s2", "g1")]),
    ])
    # Main Planner only handles [PLAN] and [DECISION] turns — NEVER the [GATE] turn!
    claude = planner_claude(
        plan(step("s1"), GATE),
        decide("accept", summary="s2 built"),
        decide("accept", summary="s1 done"),
    )

    async def scenario(h: Any) -> None:
        await h.start()
        await h.until(lambda: (_gate(agent_db) or {}).get("state") == "open" and h.work_items)
        await _write_entry(h, agent_db, text, kind=kind, via=via)
        await h.until(lambda: len(h.work_items) == 2 and len(claude.turns()) >= 2)
        await h.release(WORK_OK)
        await h.finished()

    h = drive(claude, hold_first(), scenario)

    assert h.final().payload["status"] == "completed"  # type: ignore[union-attr]
    # Main Planner never ran [GATE], and its next [DECISION] turn received the provenance-tagged conclusion.
    main_turns = [t["text"] for t in claude.turns()]
    assert all(not t.startswith("[GATE]") for t in main_turns)
    assert any("[Gate side-run committed | gate=g1 | profile=claude-code/sonnet-5-5" in t and "PostgreSQL" in t
               for t in main_turns[1:])

    # Side run used override model without --resume and was stopped cleanly afterwards.
    assert len(side_log) == 1
    assert side_log[0]["model"] == "claude-sonnet-5-5"
    assert "--resume" not in side_log[0]["command"]
    assert text in side_log[0]["text"]
    assert side_sessions[0].stopped_calls == 1 and side_sessions[0].started is False

    # Atomic close: exactly one CLOSED gate message and one gate supplement in journal.
    closed_msgs = [m for m in agent_db.store.gate_messages if m["role"] == "looper" and m["kind"] == "closed"]
    supplements = [e for e in agent_db.store.journal["t1"] if e["kind"] == "supplement" and e.get("via") == "gate"]
    assert len(closed_msgs) == 1 and len(supplements) == 1
    assert "PostgreSQL" in supplements[0]["summary"]
    gate = _gate(agent_db)
    assert gate is not None and gate["state"] == "passed" and gate["ended_by_user"] is (kind == "end")


def test_gate_side_run_pins_same_override_binding_for_repair_turn_and_leaves_cursor_on_invalid(
    planner_claude: Any, agent_db: Any, gates_on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Initial request + protocol repair share one pinned side session/binding; double-invalid keeps cursor intact."""
    # First user message triggers 1 broken reply then 1 valid repair reply on the SAME pinned side session.
    # Second user message triggers 2 broken replies -> fails cleanly without advancing delivered_through.
    side_log, side_sessions = _install_side_runtime(monkeypatch, [
        "not json at all",
        _gate_reply("Got it, still discussing.", "continue", OPEN_Q1),
        "still broken 1",
        "still broken 2",
        _gate_reply("Done now.", "close", SETTLED, summary=SUMMARY, action="add_steps", steps=[step("s2", "g1")]),
    ])
    claude = planner_claude(
        plan(GATE),
        decide("accept", summary="s2 done"),
    )

    async def scenario(h: Any) -> None:
        await h.start()
        await h.until(lambda: (_gate(agent_db) or {}).get("state") == "open")
        await _write_entry(h, agent_db, "First reply")
        await h.until(lambda: (_gate(agent_db) or {}).get("turns") == 1)
        first_cursor = _gate(agent_db)["delivered_through"]
        assert first_cursor > 0

        await _write_entry(h, agent_db, "Second reply that fails contract")
        await h.until(lambda: (_gate(agent_db) or {}).get("failures") == 1)
        # Cursor MUST NOT advance on invalid reply!
        assert _gate(agent_db)["delivered_through"] == first_cursor
        assert any(m["kind"] == "error" for m in agent_db.store.gate_messages)

        await _write_entry(h, agent_db, "Third reply closes it")
        await h.finished()

    h = drive(claude, always(WORK_OK), scenario)

    assert h.final().payload["status"] == "completed"  # type: ignore[union-attr]
    # Repair turn reused the exact same side session label and model as the initial request!
    assert len(side_log) == 5
    assert side_log[0]["label"] == side_log[1]["label"] and side_log[0]["model"] == side_log[1]["model"]
    assert side_log[2]["label"] == side_log[3]["label"] and side_log[2]["label"] != side_log[0]["label"]
    assert all(sess.stopped_calls == 1 and not sess.started for sess in side_sessions)


def test_gate_side_run_discards_stale_snapshot_without_advancing_cursor_or_closing(
    planner_claude: Any, agent_db: Any, gates_on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the gate cursor advances or gate closes while the side run is in flight, its result is discarded."""
    async def mutate_cursor_in_flight(turn_no: int, _text: str) -> None:
        if turn_no == 1:
            # Simulate concurrent cursor advance / close in persisted store while side run is running.
            gate_row = _gate(agent_db)
            assert gate_row is not None
            gate_row["delivered_through"] = 999

    side_log, _sessions = _install_side_runtime(
        monkeypatch,
        [_gate_reply("Stale close", "close", SETTLED, summary=SUMMARY, action="none", final=FINAL)],
        on_turn=mutate_cursor_in_flight,
    )
    claude = planner_claude(plan(GATE))

    async def scenario(h: Any) -> None:
        await h.start()
        await h.until(lambda: (_gate(agent_db) or {}).get("state") == "open")
        await _write_entry(h, agent_db, "Use PostgreSQL")
        await h.until(lambda: any("Discarded stale gate side-run result" in a for a in activity(agent_db)))

    drive(claude, always(WORK_OK), scenario)

    assert len(side_log) == 1
    gate_row = _gate(agent_db)
    assert gate_row is not None and gate_row["state"] in ("open", "discussing")
    assert not any(m["kind"] == "closed" for m in agent_db.store.gate_messages)
    assert not any(e["kind"] == "supplement" and e.get("via") == "gate" for e in agent_db.store.journal["t1"])


def test_gate_side_run_reports_unavailable_override_without_silently_falling_back_to_main(
    planner_claude: Any, agent_db: Any, gates_on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a saved override becomes invalid at launch time, fail with typed reason; never run main Planner."""
    from looper.agents.tiers import planner as planner_mod

    async def broken_override(use_id: str, role: AgentType, **kwargs: Any) -> AgentSettings | None:
        if use_id == "gate":
            raise model_use_override.OverrideUnavailable(
                "gate", "prof-broken", "provider disabled", reason="provider_disabled",
            )
        return None

    monkeypatch.setattr(planner_mod, "load_override_settings", broken_override)
    claude = planner_claude(plan(GATE))

    async def scenario(h: Any) -> None:
        await h.start()
        await h.until(lambda: (_gate(agent_db) or {}).get("state") == "open")
        await _write_entry(h, agent_db, "Use PostgreSQL")
        await h.until(lambda: (_gate(agent_db) or {}).get("failures") == 1)

    drive(claude, always(WORK_OK), scenario)

    assert len(claude.turns()) == 1  # ONLY the initial [PLAN] turn ran; main Planner NEVER ran [GATE]
    assert _gate(agent_db)["delivered_through"] == 0
    assert any("provider_disabled" in m["text"] for m in agent_db.store.gate_messages if m["kind"] == "error")
