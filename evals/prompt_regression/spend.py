"""The hard spending cap of real-mode evals: one ledger per approval and one function for every Claude Code launch.

Every real launch goes through the ``claude`` wrapper ``runner.install_claude`` writes, which runs this file as
``python -I spend.py launch CONFIG.json <claude arguments...>`` (standard library only, so ``-I`` works). Under a file
lock on the ledger, ``launch_cap`` gives the process

    cap = min(per-call cap, approved - spent - reservations of the other processes - allowance)

(and, inside a case that holds a budget of its own, no more than what that budget has left less the allowance). With
nothing left (``cap <= 0``) the process is not started: exit ``REFUSED_EXIT``. Otherwise ``cap + allowance`` is
reserved on the ledger before the process starts, and it counts until the process or its case is settled. So

    sum(spent) + sum(reservations) <= approved

whatever the number of processes, jobs, runs or output directories that share the ledger.

The allowance bounds what Claude Code can spend past ``--max-budget-usd``: it checks the cap after each API request,
so one request may cross it (``overshoot_allowance``). It assumes one request in flight per process, a prompt of at
most ``ASSUMED_PROMPT_TOKENS`` priced at the dearest input rate, and at most ``MAX_OUTPUT_TOKENS`` of output. The
first two are not enforced (a session started with platform tools only is refused any built-in tool, so it starts no
subagent). The output limit is: the launcher pins ``CLAUDE_CODE_MAX_OUTPUT_TOKENS``, and ``check_sources`` reads every
source the CLI takes its environment from and refuses the launch, before anything is reserved, when one sets another
limit, a model alias, the subagent model or a context-window variable, or cannot be read.

Every launch's reservation is replaced by a real figure on that process's own evidence. A final ``result`` whose
``total_cost_usd`` is read from its output, with no input written to it and no turn event after that result,
settles at the reported cost, plus one allowance unless the exit was 0. Arguments are not read to choose another
rule. The same reported cost, with no allowance, is used when the tail is one or more events whose type is exactly
``command_lifecycle`` and nothing else, no input was written after the result, every written input was echoed, and
the process exited 0. Dollar figures the process already printed also replace the reservation once the process has
ended, when nothing after the latest figure is a new model request. The figure is the highest ``total_cost_usd``,
the highest sum of one event's ``modelUsage`` costs, or a whole line ``Total cost:`` or ``cost:``. Background task
notices (``task_notification``, ``task_started``, ``task_updated``, ``background_tasks_changed``) are not a new
model request. That charge is marked ``settled-from-records``, adds no allowance, and is never above the
reservation. A later model turn, an input after the figure, a line that is not a cost, a signal after
``command_lifecycle``, or no figure keeps the reservation (the cap plus one allowance). When the process has
exited, that open launch is marked ``unknown-cost``, beside the reason rather than inside it. The reason holds the
type names of stream events after the last result (at most 64, each at most 64 characters, a letter then letters,
digits, ``_`` or ``-``; a ``system`` event is ``system:<subtype>`` when the subtype fits the same rule and the whole
label fits in 64 characters); whether any input was written after that result; whether a result event was seen; how
many later lines were not JSON or had no string type; whether more than 64 of those events were seen; how many user
inputs the wrapper wrote and how many the stream echoed (counts only); the exit code or signal; ``process_state``
(``exited``, ``running``, ``wrapper_gone`` or ``unknown``); and ``session_id`` when the stream named one. No message
text is stored. After the server has stopped, and before its database is dropped, recorded costs for that session
can replace an exited ``unknown-cost`` reservation under the same ceiling and the same marker, and only when every
matched row has a finite cost and the tail is not a model turn. A process that is still running, or whose wrapper
is gone, is not released. The runner does not settle a launch from the case total: that total is not a cost the
process reported, and a dead wrapper can leave the child running. If the wrapper never recorded a state, that close
adds ``process_state`` only and releases nothing. The reservation is still taken before the process starts, so an
unreported launch cannot be spent twice. A case's settlement, whatever its verdict, adds the reservation of every
process still open, running or dead, to what the case recorded. An interrupted or errored case also keeps what it
held.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import plistlib
import re
import select
import signal
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from typing import Any, Iterator, Mapping

MAX_OUTPUT_TOKENS = 16_000  # the output limit of one request, pinned on every gated launch
ASSUMED_PROMPT_TOKENS = 50_000  # the largest prompt one request is assumed to carry
OUTPUT_ENV = "CLAUDE_CODE_MAX_OUTPUT_TOKENS"
MIN_CAP_USD = 0.01  # a smaller cap is not worth a launch
REFUSED_EXIT = 78
KNOWN_OUTCOMES = ("pass", "fail", "unparsed")


class EvalError(RuntimeError):
    """The eval could not run (no database, the server did not start, an API call failed)."""


class BudgetRefusal(EvalError):
    """Nothing was started because it could exceed what the ledger allows."""


class Refusal(str, Enum):
    """Why a launch's sources or flags keep it from starting."""

    OUTPUT_LIMIT = "output_limit"
    MODEL_OVERRIDE = "model_override"
    CONTEXT_OVERRIDE = "context_override"
    SOURCE_UNREADABLE = "source_unreadable"
    SUBAGENT_TOOLS = "subagent_tools"


class ProcessState(str, Enum):
    """Whether the process that would have settled a launch was still there when the reservation stayed open."""

    EXITED = "exited"
    RUNNING = "running"
    WRAPPER_GONE = "wrapper_gone"
    UNKNOWN = "unknown"


_PROCESS_STATES = frozenset(state.value for state in ProcessState)


def _wrapper_liveness(pid: object) -> str:
    """``running`` when ``pid`` is alive, ``wrapper_gone`` when it is not, ``unknown`` when it cannot be checked.

    Signal 0 checks for the process. A pid of 0 would name this process group, so it is not signaled.
    """
    if type(pid) is not int or pid <= 0:
        return ProcessState.UNKNOWN.value
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return ProcessState.WRAPPER_GONE.value
    except OSError:
        return ProcessState.UNKNOWN.value
    return ProcessState.RUNNING.value


class SourceRefusal(BudgetRefusal):
    def __init__(self, kind: Refusal, detail: str) -> None:
        super().__init__(f"not started ({kind.value}): {detail}")
        self.kind = kind


# --- The formula ----------------------------------------------------------------------------------------------------


def overshoot_allowance(input_usd: float, output_usd: float, cache_write_usd: float,
                        cache_write_1h_usd: float | None = None) -> float:
    """The most one request can cost (prices in USD per million tokens):

    ``(MAX_OUTPUT_TOKENS * output + ASSUMED_PROMPT_TOKENS * max(input, cache writes)) / 1e6``
    """
    dearest = max(input_usd, cache_write_usd, cache_write_1h_usd or 0.0)
    return (MAX_OUTPUT_TOKENS * output_usd + ASSUMED_PROMPT_TOKENS * dearest) / 1_000_000


def allowance_table() -> tuple[dict[str, float], float]:
    """The allowance of every Claude model and alias from Looper's built-in prices, and that of a model not in it
    (the dearest). Haiku 5.5 has no published price here; it takes Sonnet's, which no Haiku exceeds."""
    from looper.agents.runtimes.pricing import BUILTIN_PRICES, CLAUDE_CODE_ALIASES

    table = {name: overshoot_allowance(p.input_usd_per_mtok, p.output_usd_per_mtok, p.cache_write_usd_per_mtok,
                                       p.cache_write_1h_usd_per_mtok)
             for name, p in BUILTIN_PRICES.items() if name.startswith("claude-")}
    for alias, model in CLAUDE_CODE_ALIASES.items():
        if alias == "haiku":
            table[model] = table[CLAUDE_CODE_ALIASES["sonnet"]]
        table[alias] = table[model]
    return table, max(table.values())


def model_key(model: str | None) -> str:
    """``model`` without a context-window or date suffix, lower case."""
    name = (model or "").strip().lower().split("[", 1)[0]
    head, _, tail = name.rpartition("-")
    return head if len(tail) == 8 and tail.isdigit() else name


def model_allowance(model: str | None, table: Mapping[str, float], default: float) -> float:
    return table.get(model_key(model), default)


def launch_cap(requested: float | None, remaining: float, allowance: float,
               ceiling_left: float | None = None) -> float:
    """The cap of the next process: the smallest of what it asked for, what the ledger has left less the allowance,
    and what its case's own budget has left less the allowance. Zero or less: do not start it."""
    bounds = [remaining - allowance]
    if requested is not None:
        bounds.append(requested)
    if ceiling_left is not None:
        bounds.append(ceiling_left - allowance)
    cap = min(bounds)
    return math.floor(cap * 10_000 + 1e-6) / 10_000  # never rounded up


# --- The ledger -----------------------------------------------------------------------------------------------------


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class SpendLedger:
    """Append-only spend log of one approval, shared by every process that spends it. Rows are read from the file at
    each use, and every change is made under an exclusive lock, so a new run, process or output directory starts from
    what it holds.

    Row kinds: ``approval`` (the approved amount), a case's row (``run``; ``reserved`` until settled), ``launch``
    (one CLI process: its reservation, then what it spent) and ``refused``."""

    def __init__(self, path: Path, *, total_cap: float) -> None:
        self.path, self.total_cap = Path(path).resolve(), total_cap

    # reading

    @property
    def rows(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def approved(self) -> float | None:
        return next((float(r["usd"]) for r in self.rows if r.get("kind") == "approval"), None)

    @staticmethod
    def _runs(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Per case: its latest row, the latest row of each of its launches, and the launches made after it settled."""
        runs: dict[str, dict[str, Any]] = {}
        for row in rows:
            kind = row.get("kind")
            if kind in ("approval", "refused"):
                continue
            run = runs.setdefault(row["run"], {"case": None, "launches": {}, "late": set()})
            if kind == "launch":
                if (run["case"] and run["case"]["outcome"] != "reserved"
                        and row["launch"] not in run["launches"]):
                    run["late"].add(row["launch"])
                merged = {**run["launches"].get(row["launch"], {}), **row}
                if merged.get("state") == "done":
                    merged.pop("open_because", None)  # a settled launch has no open reason
                run["launches"][row["launch"]] = merged
            else:
                run["case"], run["late"] = row, set()
        return runs

    @staticmethod
    def _held(run: Mapping[str, Any]) -> float:
        case, launches = run["case"], run["launches"]
        if case is not None and case["outcome"] != "reserved":
            return float(case["spent_usd"]) + sum(float(launches[i]["spent_usd"]) for i in run["late"])
        used = sum(float(r["spent_usd"]) for r in launches.values())
        return max(float(case["spent_usd"]) if case else 0.0, used)

    def spent(self, model: str | None = None) -> float:
        """What is spent or still reserved (a reservation counts as spent)."""
        return self._spent(self.rows, model)

    @classmethod
    def _spent(cls, rows: list[dict[str, Any]], model: str | None = None) -> float:
        return sum(cls._held(run) for run in cls._runs(rows).values()
                   if model is None or (run["case"] or {}).get("model") == model)

    def remaining(self) -> float:
        return self.total_cap - self.spent()

    def refusals(self, run: str | None = None) -> list[str]:
        return [r["reason"] for r in self.rows if r.get("kind") == "refused" and (run is None or r["run"] == run)]

    # writing

    @contextmanager
    def locked(self) -> Iterator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(f"{self.path}.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _append(self, row: dict[str, Any]) -> None:
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def check_approval(self) -> None:
        """Refuse a total cap that is not a positive amount, or above what this ledger was approved for."""
        if not math.isfinite(self.total_cap) or self.total_cap <= 0:
            raise BudgetRefusal("the total cap must be a finite positive number")
        approved = self.approved()
        if approved is not None and self.total_cap > approved + 1e-9:
            raise BudgetRefusal(f"the ledger {self.path} holds an approval of {approved:g} USD; a total cap of "
                                f"{self.total_cap:g} is more. A new approval needs a new ledger file")

    def approve(self) -> float:
        """Tie this run to the ledger's approval: the first run records ``total_cap``; a later one may ask for less,
        never more. Returns the cap in force."""
        self.check_approval()
        with self.locked():
            self.check_approval()
            if self.approved() is None:
                self._append({"kind": "approval", "usd": self.total_cap, "at": _now()})
        return self.total_cap

    def announce(self) -> None:
        print(f"spend ledger: {self.path}; approved {self.approved():g} USD; this run's total cap "
              f"{self.total_cap:g}; spent or reserved {self.spent():.4f}; left {self.remaining():.4f}",
              file=sys.stderr, flush=True)

    def require(self, amount: float, what: str) -> None:
        """Refuse, before any CLI starts, a run that would reserve more than is left."""
        left = self.remaining()
        if amount > left + 1e-9:
            raise BudgetRefusal(f"{what} reserves {amount:.4f} USD and the ledger {self.path} has {left:.4f} of "
                                f"{self.total_cap:g} left; nothing was started")

    def reserve(self, case: str, rep: int, model: str, budget: float = 0.0, *, ceiling: bool = False) -> str:
        """Refuse what could exceed the cap, else write the case's row and return its run id. ``budget`` is held for
        the case at once; with ``ceiling`` its processes may not spend more than it."""
        with self.locked():
            spent = self._spent(self.rows)
            if spent + budget > self.total_cap + 1e-9:
                raise BudgetRefusal(f"total cap: spent {spent:.4f} + case budget {budget:g} exceeds "
                                    f"{self.total_cap:g}")
            self._check(model, budget, self.rows)
            run = uuid.uuid4().hex
            self._append({"run": run, "case": case, "rep": rep, "model": model, "spent_usd": round(budget, 6),
                          "ceiling": ceiling, "outcome": "reserved", "at": _now()})
        return run

    def _check(self, model: str, budget: float, rows: list[dict[str, Any]]) -> None:
        """A further cap of a subclass; refuses by raising ``BudgetRefusal``."""

    def settle(self, run: str, spent: float, outcome: str) -> None:
        """Replace the case's reservation with what it spent, plus the reservation of every one of its processes that
        has not settled itself (``settle_launch``), running or dead: no verdict releases those. A case that did not
        finish (any outcome but a judged one) also keeps what it held."""
        with self.locked():
            held = self._runs(self.rows)[run]
            case, launches = held["case"], held["launches"].values()
            unsettled = sum(float(r["spent_usd"]) for r in launches if r["state"] == "open")
            done = sum(float(r["spent_usd"]) for r in launches if r["state"] == "done")
            total = max(spent, done) + unsettled
            if outcome not in KNOWN_OUTCOMES or (spent <= 0 and launches):
                total = max(total, self._held(held))
            self._append({**case, "spent_usd": round(total, 6), "outcome": outcome, "at": _now()})
            self._annotate_open_processes(run)

    def refuse(self, run: str, reason: str, kind: Refusal | None = None) -> None:
        with self.locked():
            self._refused(run, reason, kind)

    def _refused(self, run: str, reason: str, kind: Refusal | None = None) -> None:
        self._append({"kind": "refused", "run": run, "reason": reason, "at": _now(),
                      **({"refusal": kind.value} if kind else {})})

    def reserve_launch(self, run: str, requested: float | None, model: str | None, allowance: float,
                       pid: int) -> tuple[str, float]:
        """The id and cap of one CLI process of case ``run``, reserved on the ledger; ``BudgetRefusal`` when it may
        not start. Every launch is settled by the same rule."""
        with self.locked():
            rows = self.rows
            held = self._runs(rows)[run]
            case = held["case"]
            used = sum(float(r["spent_usd"]) for r in held["launches"].values())
            others = self._spent(rows) - self._held(held)
            # The case's own unused hold is the room its processes spend from.
            ceiling = float(case["spent_usd"]) - used if case.get("ceiling") and case["outcome"] == "reserved" \
                else None
            cap = launch_cap(requested, self.total_cap - others - used, allowance, ceiling)
            if cap < MIN_CAP_USD:
                reason = (f"not started: {self.total_cap - others - used:.4f} USD left on the ledger"
                          + (f" and {ceiling:.4f} of the case's budget" if ceiling is not None else "")
                          + f", and one request may cross a cap by {allowance:.4f}")
                self._refused(run, reason)
                raise BudgetRefusal(reason)
            launch = uuid.uuid4().hex
            row = {"kind": "launch", "run": run, "launch": launch, "model": model, "cap_usd": cap,
                   "allowance_usd": round(allowance, 6), "spent_usd": round(cap + allowance, 6),
                   "state": "open", "pid": pid, "at": _now()}
            self._append(row)
        return launch, cap

    def settle_launch(self, run: str, launch: str, spent: float, *, settlement: str | None = None) -> None:
        row = {"kind": "launch", "run": run, "launch": launch, "spent_usd": round(spent, 6),
               "state": "done", "at": _now()}
        if settlement == SETTLED_FROM_RECORDS:
            row["settlement"] = SETTLED_FROM_RECORDS
        with self.locked():
            self._append(row)

    def note_open_launch(self, run: str, launch: str, *, tail_types: list[str], input_after_result: bool,
                         code: int, result_seen: bool, tail_unparsed: int, tail_truncated: bool,
                         inputs_written: int, inputs_echoed: int, process_state: str,
                         settlement: str | None = None, session_id: str | None = None) -> None:
        """Record why an open launch was not settled. Names, counts, flags and the exit; no stream text.

        ``unknown-cost`` sits beside the reason. ``session_id`` is inside the reason, and only when it matches
        the id rule. Callers that omit either leave the row as they did before.
        """
        state_name = process_state if process_state in _PROCESS_STATES else ProcessState.UNKNOWN.value
        reason = {"tail_types": list(tail_types), "input_after_result": bool(input_after_result),
                  "exit_code": code if code >= 0 else None, "signal": -code if code < 0 else None,
                  "result_seen": bool(result_seen), "tail_unparsed": max(0, int(tail_unparsed)),
                  "tail_truncated": bool(tail_truncated), "inputs_written": max(0, int(inputs_written)),
                  "inputs_echoed": max(0, int(inputs_echoed)), "process_state": state_name}
        if isinstance(session_id, str) and _SESSION_ID.fullmatch(session_id):
            reason["session_id"] = session_id
        extra = {"settlement": UNKNOWN_COST} if settlement == UNKNOWN_COST else {}
        with self.locked():
            row = self._runs(self.rows).get(run, {}).get("launches", {}).get(launch)
            if row is None or row.get("state") != "open":
                return
            self._append({**row, "open_because": reason, **extra, "at": _now()})

    def settle_open_from_records(self, run: str, records: list[Mapping[str, Any]]) -> list[str]:
        """Replace exited ``unknown-cost`` reservations with recorded session costs. Returns the launches released.

        A launch is released only when the process has exited, the tail is not a model turn, and every record for
        its session has a finite cost of at least 0. The charge is the sum of those costs, and never more than the
        reservation. A missing cost, another session, a launch that is still running, or a wrapper that is gone
        leaves the reservation. Two launches that name one session are each clamped to their own reservation, so
        the approval still holds.
        """
        grouped: dict[str, list[float | None]] = {}
        for record in records:
            session = record.get("session_id")
            if isinstance(session, str):
                grouped.setdefault(session, []).append(_finite_cost(record.get("cost_usd")))
        released: list[str] = []
        with self.locked():
            launches = self._runs(self.rows).get(run, {}).get("launches", {})
            for launch_id, row in launches.items():
                if row.get("state") != "open" or row.get("settlement") != UNKNOWN_COST:
                    continue
                reason = row.get("open_because")
                if not isinstance(reason, dict) or reason.get("process_state") != ProcessState.EXITED.value:
                    continue
                if _records_blocked(reason):
                    continue
                session = reason.get("session_id")
                costs = grouped.get(session) if isinstance(session, str) else None
                if not costs or any(cost is None for cost in costs):
                    continue
                reservation = float(row["spent_usd"])
                if "cap_usd" in row and "allowance_usd" in row:
                    reservation = min(reservation,
                                      round(float(row["cap_usd"]) + float(row["allowance_usd"]), 6))
                charge = min(float(sum(cost for cost in costs if cost is not None)), reservation)
                self._append({"kind": "launch", "run": run, "launch": launch_id, "spent_usd": round(charge, 6),
                              "state": "done", "settlement": SETTLED_FROM_RECORDS, "at": _now()})
                released.append(launch_id)
        return released

    def note_process_states(self, run: str) -> None:
        """Record wrapper liveness for open launches the wrapper itself did not describe. Releases nothing."""
        with self.locked():
            self._annotate_open_processes(run)

    def _annotate_open_processes(self, run: str) -> None:
        launches = self._runs(self.rows).get(run, {}).get("launches", {})
        for launch, row in launches.items():
            if row.get("state") != "open":
                continue
            current = row.get("open_because")
            if isinstance(current, dict) and current.get("process_state") in _PROCESS_STATES:
                continue
            state = _wrapper_liveness(row.get("pid"))
            reason = {**current, "process_state": state} if isinstance(current, dict) else {"process_state": state}
            self._append({**row, "open_because": reason, "at": _now()})


class SpendScope:
    """One case on the ledger, as ``install_claude`` gives it to the wrapper. ``launch_limit`` bounds every call,
    one that sets its own cap included."""

    def __init__(self, ledger: SpendLedger, run: str, *, launch_limit: float | None = None) -> None:
        self.ledger, self.run, self.launch_limit = ledger, run, launch_limit

    @classmethod
    def open(cls, ledger: SpendLedger, case: str, rep: int, model: str, *,
             launch_limit: float | None = None) -> "SpendScope":
        return cls(ledger, ledger.reserve(case, rep, model), launch_limit=launch_limit)

    def refusal(self) -> str | None:
        return next(iter(self.ledger.refusals(self.run)), None)

    def settle(self, spent: float | None, outcome: str) -> None:
        self.ledger.settle(self.run, float(spent or 0.0), outcome if spent is not None else "unknown")

    def settle_closed_resident(self, reported: float | None) -> None:
        """The runner has stopped this case's server. It does not settle a launch.

        ``reported`` is not a cost the process recorded on its own final result, and a dead wrapper can leave the
        child running, so nothing is released. An open launch the wrapper never described gets ``process_state`` only.
        """
        self.ledger.note_process_states(self.run)


def launcher_config(scope: SpendScope | None, *, command: list[str], env: Mapping[str, str],
                    per_call: float | None) -> dict[str, Any]:
    """The wrapper's settings; without a ``scope`` there is no ledger, and every model call is refused.

    Every launch is settled by the same rule. The arguments are not read to choose another one.
    """
    if scope is None:
        return {"ledger": None, "command": command, "env": dict(env)}
    table, default = allowance_table()
    return {"ledger": str(scope.ledger.path), "total_cap": scope.ledger.total_cap, "run": scope.run,
            "per_call": per_call, "launch_limit": scope.launch_limit, "allowances": table,
            "default_allowance": default, "command": command, "env": dict(env),
            "managed": [str(path) for path in MANAGED_SETTINGS]}


def open_ledger(path: Path | None, total_cap: float | None) -> SpendLedger:
    """A real run's ledger, tied to its approval and printed: the one file every run of that approval shares, wherever
    its output goes."""
    if path is None or total_cap is None:
        raise BudgetRefusal("real mode needs --ledger (the approval's one spend ledger, outside any --out-dir "
                            "choice) and --total-cap-usd (the approved amount)")
    ledger = SpendLedger(path, total_cap=total_cap)
    ledger.approve()
    ledger.announce()
    return ledger


def preflight(ledger: SpendLedger, models: list[str | None], case_budget: float | None) -> None:
    """Refuse a run that cannot start its first process, or (with ``case_budget``) its first case, before any CLI
    starts."""
    table, default = allowance_table()
    allowance = max(model_allowance(m, table, default) for m in [m for m in models if m] or ["sonnet"])
    ledger.require(max(MIN_CAP_USD + allowance, case_budget or 0.0), "the first launch of this run")


# --- The sources of a launch's environment ---------------------------------------------------------------------------

# The administrator's settings (each file's ``managed-settings.d`` is read too) and managed preferences.
MANAGED_SETTINGS = (Path("/Library/Application Support/ClaudeCode/managed-settings.json"),
                    Path("/etc/claude-code/managed-settings.json"),
                    Path("/Library/Managed Preferences/com.anthropic.claudecode.plist"),
                    Path("/Library/Managed Preferences") / os.environ.get("USER", "") /
                    "com.anthropic.claudecode.plist")
LAYERS = ("user", "project", "local")
# Variables that change which model a request goes to, and so its price.
MODEL_NAMES = re.compile(r"ANTHROPIC_MODEL|ANTHROPIC_DEFAULT_[A-Z0-9_]*MODEL|ANTHROPIC_SMALL_FAST_MODEL"
                         r"|CLAUDE_CODE_SUBAGENT_MODEL")
# Variables that change how large one request's prompt may grow.
CONTEXT_NAMES = frozenset({"CLAUDE_CODE_MAX_CONTEXT_TOKENS", "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
                           "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", "DISABLE_COMPACT", "DISABLE_AUTO_COMPACT",
                           "ANTHROPIC_BETAS"})
PLATFORM_TOOLS_ONLY = "mcp__looper__*"  # the whole allow rule of a session with Looper's own tools alone


def flag_values(args: list[str], flag: str) -> list[str | None]:
    """Every value ``flag`` is given in ``args``; ``None`` for one without a value."""
    values: list[str | None] = []
    for index, arg in enumerate(args):
        if arg == flag:
            values.append(args[index + 1] if index + 1 < len(args) else None)
        elif arg.startswith(flag + "="):
            values.append(arg.split("=", 1)[1])
    return values


def _document(source: str, path: Path | None = None, text: str | None = None, *,
              required: bool = False) -> dict[str, Any]:
    """One source's settings object; ``{}`` for a file that is not there (unless ``required``)."""
    try:
        if path is None:
            found = json.loads(text or "")
        else:
            try:
                data = path.read_bytes()
            except (FileNotFoundError, NotADirectoryError):
                if required:
                    raise
                return {}
            found = plistlib.loads(data) if path.suffix == ".plist" else json.loads(data.decode("utf-8-sig"))
        if not isinstance(found, dict) or not isinstance(found.get("env") or {}, dict):
            raise ValueError
    except Exception as exc:  # the message of a parse error may quote the file: name only its type
        raise SourceRefusal(Refusal.SOURCE_UNREADABLE,
                            f"{source} cannot be read or parsed ({type(exc).__name__})") from None
    return found


def _check_names(source: str, env: Mapping[str, Any]) -> None:
    for name in sorted(env):
        if MODEL_NAMES.fullmatch(name):
            raise SourceRefusal(Refusal.MODEL_OVERRIDE, f"{source} sets {name}")
        if name in CONTEXT_NAMES:
            raise SourceRefusal(Refusal.CONTEXT_OVERRIDE, f"{source} sets {name}")


def _sources(args: list[str], env: Mapping[str, str], cwd: Path,
             managed: list[str]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Every settings object this launch takes an ``env`` from."""
    for value in flag_values(args, "--settings"):
        if value is None:
            raise SourceRefusal(Refusal.SOURCE_UNREADABLE, "--settings has no value")
        if value.lstrip().startswith(("{", "[")):
            yield "--settings", _document("--settings", text=value)
        else:
            yield "--settings", _document("--settings", cwd / value, required=True)
    selected: set[str] = set()
    chosen = flag_values(args, "--setting-sources")
    for value in chosen:
        names = None if value is None else {name.strip() for name in value.split(",") if name.strip()}
        if names is None or names - set(LAYERS):
            raise SourceRefusal(Refusal.SOURCE_UNREADABLE, "--setting-sources names a layer that is not known")
        selected |= names
    if not chosen:
        selected = set(LAYERS)
    home = Path(env.get("HOME") or Path.home())
    custom = env.get("CLAUDE_CONFIG_DIR")
    config = Path(custom).expanduser() if custom else home / ".claude"
    files: list[tuple[str, Path]] = []
    if "user" in selected:
        files.append(("the user settings", config / "settings.json"))
    # The project's directory, and those above it up to the repository root.
    directories = [cwd]
    root = next((directory for directory in (cwd, *cwd.parents) if (directory / ".git").exists()), cwd)
    while directories[-1] != root:
        directories.append(directories[-1].parent)
    for layer, name in (("project", "settings.json"), ("local", "settings.local.json")):
        if layer in selected:
            files += [(f"the {layer} settings", directory / ".claude" / name) for directory in directories]
    # Read whatever the layers: the global configuration and the administrator's settings.
    files += [("the global configuration", (config if custom else home) / ".claude.json"),
              ("the global configuration", config / ".config.json"),
              ("the remote managed settings", config / "remote-settings.json")]
    for path in map(Path, managed):
        files.append(("the managed settings", path))
        if path.suffix == ".json":
            try:
                drop_ins = sorted(entry for entry in path.with_suffix(".d").iterdir() if entry.suffix == ".json")
            except (FileNotFoundError, NotADirectoryError):
                drop_ins = []
            except OSError as exc:
                raise SourceRefusal(Refusal.SOURCE_UNREADABLE,
                                    f"the managed settings cannot be listed ({type(exc).__name__})") from None
            files += [("the managed settings", entry) for entry in drop_ins]
    for source, path in files:
        yield source, _document(source, path)


def check_sources(args: list[str], env: Mapping[str, str], cwd: Path, managed: list[str]) -> None:
    """Refuse (``SourceRefusal``) a launch whose price or size assumptions a source of its environment changes, or
    cannot be shown not to. Only key names and the output limit's number are read into a message."""
    if flag_values(args, "--allowedTools") == [PLATFORM_TOOLS_ONLY]:
        if set(flag_values(args, "--tools")) != {""} or flag_values(args, "--agents"):
            raise SourceRefusal(Refusal.SUBAGENT_TOOLS,
                                "a session with platform tools only may have no built-in tool and no subagent")
    _check_names("the process environment", env)  # its output limit is the launcher's own
    for source, document in _sources(args, env, cwd, managed):
        settings = document.get("env") or {}
        if OUTPUT_ENV in settings:
            value = str(settings[OUTPUT_ENV]).strip()
            if value != str(MAX_OUTPUT_TOKENS):
                shown = value if value.isdigit() else "a value that is not a number"
                raise SourceRefusal(Refusal.OUTPUT_LIMIT, f"{source} sets {OUTPUT_ENV} to {shown}, not "
                                                          f"{MAX_OUTPUT_TOKENS}")
        _check_names(source, settings)
        if "modelOverrides" in document:
            raise SourceRefusal(Refusal.MODEL_OVERRIDE, f"{source} sets modelOverrides")
        # --model wins over a saved model; the global configuration's keys other than env are not settings.
        if "model" in document and source != "the global configuration" and not flag_values(args, "--model"):
            raise SourceRefusal(Refusal.MODEL_OVERRIDE, f"{source} sets model and the launch names none")


# --- The launcher ---------------------------------------------------------------------------------------------------

FLAG = "--max-budget-usd"


def spends_nothing(args: list[str]) -> bool:
    """The calls that reach no model: exactly a version or help question, and ``auth status``. A server asks
    ``--version``, ``auth --help`` and ``auth status`` as it starts."""
    return (args in (["--version"], ["-v"], ["--help"], ["-h"], ["auth", "--help"])
            or args[:2] == ["auth", "status"])


def split_budget(args: list[str]) -> tuple[list[str], float | None, str | None]:
    """``args`` without any budget flag, the call's own cap (the last one, as the CLI reads it) and its model."""
    rest: list[str] = []
    own: float | None = None
    model: str | None = None
    index = 0
    while index < len(args):
        arg = args[index]
        value = None
        if arg == FLAG or arg.startswith(FLAG + "="):
            if "=" in arg:
                value = arg.split("=", 1)[1]
            else:
                index += 1
                value = args[index] if index < len(args) else ""
            own = float(value)  # an unreadable cap stops the launch
            if not math.isfinite(own):
                raise ValueError(f"{FLAG} {value} is not a finite number")
        else:
            rest.append(arg)
            if arg == "--model" and index + 1 < len(args):
                model = args[index + 1]
            elif arg.startswith("--model="):
                model = arg.split("=", 1)[1]
        index += 1
    return rest, own, model


# What a stream may say after a result without a turn having started.
BETWEEN_TURNS = frozenset({"control_response", "keep_alive", "rate_limit_event"})
# Exact event types that may follow a final usable result and still settle at the reported cost on exit 0.
# Nothing else may be in the tail. A non-zero exit or a signal keeps the reservation, so this is not
# BETWEEN_TURNS (those settle with one allowance when the exit is not 0).
_SETTLED_TAIL = frozenset({"command_lifecycle"})
# A background task notice is bookkeeping. It does not start a model request and does not keep a reservation.
_BACKGROUND_SUBTYPES = frozenset({
    "task_notification", "task_started", "task_updated", "background_tasks_changed",
})
_BACKGROUND_LABELS = frozenset(f"system:{name}" for name in _BACKGROUND_SUBTYPES)
SETTLED_FROM_RECORDS = "settled-from-records"
UNKNOWN_COST = "unknown-cost"
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
# A cost the CLI printed as its own line. Anything around the figure is not a cost and is not stored.
_COST_LINE = re.compile(r"(?i)^(?:total cost|cost):\s*\$?\s*(\d+(?:\.\d+)?)\s*(?:usd)?\s*$")


def _finite_cost(value: object) -> float | None:
    """A non-negative finite number of dollars, or ``None``. ``bool`` is not a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return float(value)


def _records_blocked(reason: Mapping[str, Any]) -> bool:
    """True when the tail may be a model request the records do not include yet."""
    if reason.get("input_after_result") or reason.get("tail_unparsed") or reason.get("tail_truncated"):
        return True
    if reason.get("inputs_written") != reason.get("inputs_echoed"):
        return True
    labels = reason.get("tail_types") or []
    if not isinstance(labels, list):
        return True
    return any(label not in _BACKGROUND_LABELS for label in labels)


_TYPE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}\Z")
_TAIL_LIMIT = 64  # type names kept after the last result; further events set tail_truncated, and no text is kept
_LABEL_LIMIT = 64


def _event_label(event: Mapping[str, Any], kind: object) -> str | None:
    """The tail name for one event, or ``None`` when the name is not kept.

    A ``system`` event keeps ``system:<subtype>`` when both parts match the name rule and the label fits in 64
    characters. Any other kept event keeps its type. A name that fails the rule is not stored.
    """
    if not isinstance(kind, str) or _TYPE_NAME.fullmatch(kind) is None:
        return None
    if kind == "system":
        subtype = event.get("subtype")
        if isinstance(subtype, str) and _TYPE_NAME.fullmatch(subtype) is not None:
            labeled = f"system:{subtype}"
            if len(labeled) <= _LABEL_LIMIT:
                return labeled
    return kind


class TurnState:
    """What a process's own streams show about its spend. ``cost`` is the highest ``total_cost_usd`` of its results;
    ``finished`` holds only while the last of them has had no input and no turn event after it.
    ``command_lifecycle`` after the result does not count as finished: a non-zero exit keeps the reservation.
    ``reported_cost_for_lifecycle_tail`` is that reported cost only when the tail is exactly that type.
    ``evidence_cost`` is the best dollar figure still safe to charge when the clean result is not finished: it goes
    stale when a model turn, an input, or a non-cost line follows it. Background task notices do not stale it.

    The open-launch facts name stream events after that last result, count lines that were not events, and count
    user inputs written and echoed. They keep no message text. ``session_id`` is included only when one was seen.
    """

    def __init__(self) -> None:
        self.cost: float | None = None
        self._finished = False
        self._partial = b""
        # Messages written and not yet echoed. A process that echoes (--replay-user-messages) does so when a turn takes
        # the message, so one still waiting has a turn to come; one that never echoes says nothing either way.
        self._waiting: set[str] = set()
        self._echoes = False
        self._lock = threading.Lock()
        self._saw_result = False
        self._result_seen = False
        self._tail_types: list[str] = []
        self._tail_events = 0
        self._tail_exact = True
        self._tail_unparsed = 0
        self._tail_truncated = False
        self._input_after_result = False
        self._inputs_written = 0
        self._inputs_echoed = 0
        self._usage_cost: float | None = None
        self._usage_stale = False
        self._session_id: str | None = None

    @property
    def finished(self) -> bool:
        return self._finished and not (self._echoes and self._waiting)

    def reported_cost_for_lifecycle_tail(self, code: int) -> float | None:
        """The reported cost when exit is 0 and only ``command_lifecycle`` followed the last usable result.

        ``None`` leaves the launch on the existing rule: a clean result, or open at the reservation.
        """
        with self._lock:
            if code != 0 or self.cost is None or not self._saw_result:
                return None
            if self._input_after_result or self._inputs_written != self._inputs_echoed:
                return None
            if self._tail_unparsed or self._tail_events < 1 or not self._tail_exact:
                return None
            return self.cost

    def evidence_cost(self) -> float | None:
        """The newest safe dollar figure, or ``None`` when a later model turn means it is only a lower bound.

        A message still waiting to be echoed is a turn that has not started, the same rule as ``finished``.
        """
        with self._lock:
            if self._usage_stale or self._usage_cost is None or (self._echoes and self._waiting):
                return None
            return self._usage_cost

    def open_facts(self) -> dict[str, Any]:
        with self._lock:
            facts = {"tail_types": list(self._tail_types), "input_after_result": self._input_after_result,
                     "result_seen": self._result_seen, "tail_unparsed": self._tail_unparsed,
                     "tail_truncated": self._tail_truncated, "inputs_written": self._inputs_written,
                     "inputs_echoed": self._inputs_echoed}
            if self._session_id is not None:
                facts["session_id"] = self._session_id
            return facts

    def _note_usage(self, amount: float) -> None:
        """Keep the higher figure. A new figure is current: an earlier turn no longer makes it stale."""
        self._usage_cost = max(self._usage_cost or 0.0, amount)
        self._usage_stale = False

    def _note_session(self, event: Mapping[str, Any]) -> None:
        raw = event.get("session_id")
        if isinstance(raw, str) and _SESSION_ID.fullmatch(raw):
            self._session_id = raw

    def _event_dollars(self, event: Mapping[str, Any]) -> float | None:
        """The dollars on one event: ``total_cost_usd`` and the sum of that event's ``modelUsage`` costs.

        Usage totals are cumulative, so callers keep the max across events and do not add events together.
        """
        total = _finite_cost(event.get("total_cost_usd"))
        usage = event.get("modelUsage")
        summed: float | None = None
        if isinstance(usage, dict):
            parts = [_finite_cost(item.get("costUSD")) for item in usage.values() if isinstance(item, dict)]
            kept = [part for part in parts if part is not None]
            if kept:
                summed = float(sum(kept))
        if total is None:
            return summed
        if summed is None:
            return total
        return max(total, summed)

    def _starts_turn(self, kind: object, event: Mapping[str, Any]) -> bool:
        """True when this event may be a model request the latest dollar figure does not include."""
        if not isinstance(kind, str) or kind in BETWEEN_TURNS:
            return False
        return not (kind == "system" and event.get("subtype") in _BACKGROUND_SUBTYPES)

    def _begin_evidence(self) -> None:
        """A printed cost line is a new evidence boundary. Later events are a tail, as after a result."""
        self._saw_result = True
        self._tail_types = []
        self._tail_events = 0
        self._tail_exact = True
        self._tail_unparsed = 0
        self._tail_truncated = False
        self._input_after_result = False

    def _note_tail(self, event: Mapping[str, Any], kind: object) -> None:
        if not self._saw_result:
            return
        self._tail_events += 1
        if self._tail_events > _TAIL_LIMIT:
            self._tail_truncated = True
        if kind not in _SETTLED_TAIL:
            self._tail_exact = False
        label = _event_label(event, kind)
        if label is not None and len(self._tail_types) < _TAIL_LIMIT:
            self._tail_types.append(label)

    def _note_unparsed(self) -> None:
        if self._usage_cost is not None:
            self._usage_stale = True
        if self._saw_result:
            self._tail_unparsed += 1
            self._finished = False
            self._tail_exact = False

    def written(self, data: bytes) -> None:
        with self._lock:
            if data and self._saw_result:
                self._input_after_result = True
            if data and self._usage_cost is not None:
                self._usage_stale = True
            self._finished = False
            *lines, self._partial = (self._partial + data).split(b"\n")
            for line in lines:
                try:
                    message = json.loads(line)
                    if message["type"] == "user":
                        self._waiting.add(str(message["uuid"]))
                        self._inputs_written += 1
                except (ValueError, KeyError, TypeError):
                    continue

    def said(self, line: bytes) -> None:
        if not line.strip():
            return
        try:
            event = json.loads(line)
        except ValueError:
            event = None
        if not isinstance(event, dict):
            text = line.decode("utf-8", "replace").strip()
            match = _COST_LINE.fullmatch(text)
            with self._lock:
                if match:
                    self._begin_evidence()
                    self._note_usage(float(match.group(1)))
                else:
                    self._note_unparsed()
            return
        kind = event.get("type")
        with self._lock:
            self._note_session(event)
            dollars = self._event_dollars(event)
            if kind == "result":
                self._result_seen = True
                reported = event.get("total_cost_usd")
                valid = (isinstance(reported, (int, float)) and not isinstance(reported, bool)
                         and reported >= 0)
                self._finished = valid
                if valid:
                    self.cost = max(self.cost or 0.0, float(reported))
                    self._saw_result = True
                    self._tail_types = []
                    self._tail_events = 0
                    self._tail_exact = True
                    self._tail_unparsed = 0
                    self._tail_truncated = False
                    self._input_after_result = False
                elif self._saw_result:
                    self._note_tail(event, kind)
                if dollars is None and self._usage_cost is not None:
                    self._usage_stale = True
            elif not isinstance(kind, str):
                # A type that is not a string (an object, a number, null) is not a name and must not be hashed.
                self._note_unparsed()
            else:
                if kind not in BETWEEN_TURNS:
                    self._finished = False
                self._note_tail(event, kind)
                if self._starts_turn(kind, event) and self._usage_cost is not None:
                    self._usage_stale = True
            if dollars is not None:
                self._note_usage(dollars)
            if isinstance(kind, str) and kind == "user" and str(event.get("uuid")) in self._waiting:
                self._waiting.remove(str(event.get("uuid")))
                self._echoes = True
                self._inputs_echoed += 1


def _relay(child: subprocess.Popen[bytes], state: TurnState, ended: threading.Event) -> None:
    """Pass the input through to the process, noting it first. Once the process has ended, what is still unread
    counts as written to it."""
    assert child.stdin is not None
    target = child.stdin.fileno()
    try:
        while True:
            over = ended.is_set()
            if not select.select([0], [], [], 0 if over else 0.05)[0]:
                if over:
                    return
                continue
            data = os.read(0, 65536)
            if not data:
                return
            state.written(data)
            if over:
                return
            while data:
                data = data[os.write(target, data):]
    except (OSError, ValueError):
        pass  # no input to read, or the process no longer reads it (what was read is already noted)
    finally:
        try:
            child.stdin.close()
        except OSError:
            pass


def _pump(child: subprocess.Popen[bytes], state: TurnState) -> None:
    """Pass the process's output through, noting each line before its reader can answer it."""
    assert child.stdout is not None
    out = sys.stdout.buffer
    for line in iter(child.stdout.readline, b""):
        state.said(line)
        try:
            out.write(line)
            out.flush()
        except (BrokenPipeError, ValueError):
            out = open(os.devnull, "wb")  # the reader left; keep draining so the process can end


def launch(config_path: str, args: list[str]) -> int:
    config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    command, env = config["command"], {**os.environ, **config["env"]}
    if spends_nothing(args):
        os.execvpe(command[0], [*command, *args], env)
    if config["ledger"] is None:
        print("eval spending cap: not started: a real Claude Code needs a spend ledger (--ledger and --total-cap-usd)",
              file=sys.stderr, flush=True)
        return REFUSED_EXIT
    ledger = SpendLedger(Path(config["ledger"]), total_cap=config["total_cap"])
    try:
        try:
            check_sources(args, env, Path.cwd(), config["managed"])
        except SourceRefusal as exc:
            ledger.refuse(config["run"], str(exc), exc.kind)
            raise
        rest, own, model = split_budget(args)
        allowance = model_allowance(model, config["allowances"], config["default_allowance"])
        requested = own if own is not None else config["per_call"]
        if config["launch_limit"] is not None:
            requested = min(requested, config["launch_limit"]) if requested is not None else config["launch_limit"]
        launch_id, cap = ledger.reserve_launch(config["run"], requested, model, allowance, os.getpid())
    except (BudgetRefusal, ValueError, IndexError, KeyError, OSError) as exc:
        print(f"eval spending cap: {exc}", file=sys.stderr, flush=True)
        return REFUSED_EXIT
    env[OUTPUT_ENV] = str(MAX_OUTPUT_TOKENS)
    child: subprocess.Popen[bytes] | None = None
    pending: list[int] = []

    def forward(signum: int, _frame: Any) -> None:
        if child is None:
            pending.append(signum)
        elif child.poll() is None:
            child.send_signal(signum)

    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, forward)
    child = subprocess.Popen([*command, *rest, FLAG, f"{cap:.4f}"], env=env, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, close_fds=False)
    for signum in pending:
        child.send_signal(signum)
    state, ended = TurnState(), threading.Event()
    relay = threading.Thread(target=_relay, args=(child, state, ended), daemon=True)
    relay.start()
    _pump(child, state)
    code = child.wait()
    ended.set()
    relay.join(timeout=5)
    # Its own evidence. A final result with no input and no turn event after it settles at the reported cost, plus
    # one allowance unless the exit was 0. A final result followed only by command_lifecycle settles at the
    # reported cost on exit 0, with no allowance. A process that has ended, and whose latest dollar figure was not
    # followed by a model turn, settles at that figure (never above the reservation, no allowance). Anything else
    # keeps the reservation. Once the process has exited, that open row is marked unknown-cost.
    relay_done = not relay.is_alive()
    lifecycle_cost = state.reported_cost_for_lifecycle_tail(code) if relay_done else None
    usage = state.evidence_cost() if relay_done else None
    try:
        child_state = (ProcessState.EXITED if child.poll() is not None else ProcessState.RUNNING).value
    except OSError:
        child_state = ProcessState.UNKNOWN.value
    if relay_done and state.cost is not None and state.finished:
        ledger.settle_launch(config["run"], launch_id, state.cost if code == 0 else state.cost + allowance)
    elif lifecycle_cost is not None:
        ledger.settle_launch(config["run"], launch_id, lifecycle_cost)
    elif relay_done and child_state == ProcessState.EXITED.value and usage is not None:
        reservation = round(cap + allowance, 6)
        ledger.settle_launch(config["run"], launch_id, min(usage, reservation), settlement=SETTLED_FROM_RECORDS)
    else:
        facts = state.open_facts()
        ledger.note_open_launch(config["run"], launch_id, tail_types=facts["tail_types"],
                                input_after_result=facts["input_after_result"], code=code,
                                result_seen=facts["result_seen"], tail_unparsed=facts["tail_unparsed"],
                                tail_truncated=facts["tail_truncated"], inputs_written=facts["inputs_written"],
                                inputs_echoed=facts["inputs_echoed"], process_state=child_state,
                                settlement=UNKNOWN_COST if child_state == ProcessState.EXITED.value else None,
                                session_id=facts.get("session_id"))
    if code < 0:  # end the way the process did; SIGKILL cannot be caught or handled
        try:
            signal.signal(-code, signal.SIG_DFL)
            os.kill(os.getpid(), -code)
        except OSError:
            return 128 - code
    return code if code >= 0 else 128 - code


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[0] != "launch":
        print("usage: spend.py launch CONFIG.json <claude arguments...>", file=sys.stderr)
        return 2
    return launch(argv[1], argv[2:])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
