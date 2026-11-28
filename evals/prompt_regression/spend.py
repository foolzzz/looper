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
most ``ASSUMED_PROMPT_TOKENS`` priced at the dearest input rate, and at most ``MAX_OUTPUT_TOKENS`` of output, which
the launcher pins with ``CLAUDE_CODE_MAX_OUTPUT_TOKENS``. A request outside those assumptions can exceed it.

A reservation is replaced by a real figure only on evidence: the process ended after a final ``result`` whose
``total_cost_usd`` is read from its output (plus one allowance unless it exited 0), or the runner settles a case that
completed cleanly with its recorded cost. A process killed with a turn in flight, or with the launcher killed too, and
an interrupted or errored case keep their reservations.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import signal
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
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


def _alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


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
                run["launches"][row["launch"]] = {**run["launches"].get(row["launch"], {}), **row}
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
        """Replace the case's reservation with what it spent. A case that did not finish (any outcome but a judged
        one) keeps its whole reservation and those of its processes: what a killed one spent is not known. So does a
        process of the case that is still running."""
        with self.locked():
            held = self._runs(self.rows)[run]
            case, launches = held["case"], held["launches"].values()
            running = sum(float(r["spent_usd"]) for r in launches if r["state"] == "open" and _alive(r.get("pid")))
            if outcome in KNOWN_OUTCOMES and (spent > 0 or not launches):
                done = sum(float(r["spent_usd"]) for r in launches if r["state"] == "done")
                total = max(spent, done) + running
            else:
                total = max(spent, self._held(held))
            self._append({**case, "spent_usd": round(total, 6), "outcome": outcome, "at": _now()})

    def reserve_launch(self, run: str, requested: float | None, model: str | None, allowance: float,
                       pid: int) -> tuple[str, float]:
        """The id and cap of one CLI process of case ``run``, reserved on the ledger; ``BudgetRefusal`` when it may
        not start."""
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
                self._append({"kind": "refused", "run": run, "reason": reason, "at": _now()})
                raise BudgetRefusal(reason)
            launch = uuid.uuid4().hex
            self._append({"kind": "launch", "run": run, "launch": launch, "model": model, "cap_usd": cap,
                          "allowance_usd": round(allowance, 6), "spent_usd": round(cap + allowance, 6),
                          "state": "open", "pid": pid, "at": _now()})
        return launch, cap

    def settle_launch(self, run: str, launch: str, spent: float) -> None:
        with self.locked():
            self._append({"kind": "launch", "run": run, "launch": launch, "spent_usd": round(spent, 6),
                          "state": "done", "at": _now()})


class SpendScope:
    """One case on the ledger, as ``install_claude`` gives it to the wrapper. ``launch_limit`` bounds every call,
    one that sets its own cap included."""

    def __init__(self, ledger: SpendLedger, run: str, *, launch_limit: float | None = None) -> None:
        self.ledger, self.run, self.launch_limit = ledger, run, launch_limit

    @classmethod
    def open(cls, ledger: SpendLedger, case: str, rep: int, model: str) -> "SpendScope":
        return cls(ledger, ledger.reserve(case, rep, model))

    def refusal(self) -> str | None:
        return next(iter(self.ledger.refusals(self.run)), None)

    def settle(self, spent: float | None, outcome: str) -> None:
        self.ledger.settle(self.run, float(spent or 0.0), outcome if spent is not None else "unknown")


def launcher_config(scope: SpendScope | None, *, command: list[str], env: Mapping[str, str],
                    per_call: float | None) -> dict[str, Any]:
    """The wrapper's settings; without a ``scope`` there is no ledger, and every model call is refused."""
    if scope is None:
        return {"ledger": None, "command": command, "env": dict(env)}
    table, default = allowance_table()
    return {"ledger": str(scope.ledger.path), "total_cap": scope.ledger.total_cap, "run": scope.run,
            "per_call": per_call, "launch_limit": scope.launch_limit, "allowances": table,
            "default_allowance": default, "command": command, "env": dict(env)}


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


def _pump(child: subprocess.Popen[bytes]) -> tuple[float | None, bool]:
    """Pass the process's output through; the highest ``total_cost_usd`` of its results, and whether the last thing
    it said about a turn was a result (no turn left in flight)."""
    cost: float | None = None
    finished = False
    assert child.stdout is not None
    out = sys.stdout.buffer
    for line in iter(child.stdout.readline, b""):
        try:
            out.write(line)
            out.flush()
        except (BrokenPipeError, ValueError):
            out = open(os.devnull, "wb")  # the reader left; keep draining so the process can end
        try:
            event = json.loads(line)
            kind = event.get("type")
        except (ValueError, AttributeError):
            continue
        if kind in ("assistant", "stream_event"):
            finished = False
        elif kind == "result":
            finished = True
            reported = event.get("total_cost_usd")
            if isinstance(reported, (int, float)) and not isinstance(reported, bool) and reported >= 0:
                cost = max(cost or 0.0, float(reported))
            else:
                finished = False
    return cost, finished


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
    child = subprocess.Popen([*command, *rest, FLAG, f"{cap:.4f}"], env=env, stdout=subprocess.PIPE, close_fds=False)
    for signum in pending:
        child.send_signal(signum)
    cost, finished = _pump(child)
    code = child.wait()
    if finished and cost is not None:  # ended with no turn in flight: what it reported, plus one request if cut off
        ledger.settle_launch(config["run"], launch_id, cost if code == 0 else cost + allowance)
    if code < 0:  # end the way the process did
        signal.signal(-code, signal.SIG_DFL)
        os.kill(os.getpid(), -code)
    return code if code >= 0 else 128 - code


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[0] != "launch":
        print("usage: spend.py launch CONFIG.json <claude arguments...>", file=sys.stderr)
        return 2
    return launch(argv[1], argv[2:])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
