"""Retain adoptable kept runs and end other leftovers before steps resume."""

import asyncio
import errno
import logging
import os
import shutil
import signal
import stat
import tempfile
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from ..db import plans
from ..db.connection import get_pool
from . import proc_tree
from .agent_settings import AgentType
from .kept_run import RunHold
from .keeper import DETACH, GRANT, MANIFEST, STDOUT, RUNS_DIR, STATE, STATE_FORMAT, EndReason, KeeperState, read_json, write_json

logger = logging.getLogger(__name__)
_QUARANTINE_KEEP = 20
_QUARANTINE_FILE_BYTES = 64 * 1024
HANDOFF = "handoff.json"
HANDOFF_FORMAT = 2


def write_handoff(runtime_root: Path, *, epoch: int, detached: Sequence[str], finishing: Sequence[str],
                  other: Mapping[str, Sequence[str]],
                  persisted_receipts: Sequence[str] = ()) -> None:
    """Persist the actual detach outcomes of a planned shutdown so upgrade accounting reconciles cleanly."""
    runs = runtime_root / RUNS_DIR
    runs.mkdir(parents=True, exist_ok=True)
    payload = {
        "format": HANDOFF_FORMAT,
        "epoch": epoch,
        "detached": list(detached),
        "finishing": list(finishing),
        "persisted_receipts": list(dict.fromkeys(str(rid) for rid in persisted_receipts if rid)),
        "other": {str(k): list(v) for k, v in other.items() if v},
    }
    try:
        write_json(runs / HANDOFF, payload)
    except OSError:
        logger.warning("cannot write kept-run handoff summary to %s", runs / HANDOFF, exc_info=True)


def read_handoff(runtime_root: Path) -> dict[str, Any] | None:
    """Read the last planned shutdown's detach summary (v1 or v2), or None when absent/invalid."""
    data = read_json(runtime_root / RUNS_DIR / HANDOFF)
    if not isinstance(data, dict) or data.get("format") not in (1, HANDOFF_FORMAT):
        return None
    if not isinstance(data.get("detached"), list) or not isinstance(data.get("finishing"), list):
        return None
    if data.get("format") == 1:
        data = {**data, "persisted_receipts": []}
    elif not isinstance(data.get("persisted_receipts"), list):
        return None
    return data


def clear_handoff(runtime_root: Path) -> None:
    try:
        (runtime_root / RUNS_DIR / HANDOFF).unlink()
    except FileNotFoundError:
        pass
    except OSError:
        logger.debug("cannot remove kept-run handoff summary in %s", runtime_root, exc_info=True)


def _invalid_file(path: Path, field: str, value) -> None:
    logger.warning("rejected kept run=%s file=%s field=%s value=%.200r", path.parent.name, path.name, field, value)


def _quarantine(path: Path, runtime_root: Path) -> None:
    root = runtime_root / ".local" / "kept-run-quarantine"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination = Path(tempfile.mkdtemp(prefix=f"{path.name}-", dir=root))
    try:
        for name in (STATE, MANIFEST, DETACH, GRANT):
            try:
                fd = os.open(path / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                continue
            with os.fdopen(fd, "rb") as source:
                if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                    continue
                data = source.read(_QUARANTINE_FILE_BYTES)
            target = destination / name
            with target.open("xb") as output:
                target.chmod(0o600)
                output.write(data)
    except OSError:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    copies = sorted((entry for entry in root.iterdir() if entry.is_dir()),
                    key=lambda entry: (entry.stat().st_mtime_ns, entry.name))
    for entry in copies[:-_QUARANTINE_KEEP]:
        shutil.rmtree(entry)


@dataclass(frozen=True)
class KeeperRecord:
    keeper_pid: int
    keeper_started: str
    child_pid: int | None
    child_started: str | None
    state: KeeperState
    end_reason: EndReason | None
    controller_epoch: int | None
    socket: str | None

    @classmethod
    def read(cls, path: Path, *, diagnose: bool = False) -> "KeeperRecord | None":
        def invalid(name, value):
            if diagnose:
                _invalid_file(path, name, value)
            return None

        data = read_json(path)
        if data is None:
            return invalid("json", "missing or unreadable object")
        if type(data.get("format")) is not int or data["format"] != STATE_FORMAT:
            return invalid("format", data.get("format"))
        try:
            values = {}
            for name in cls.__dataclass_fields__:
                if name not in data:
                    return invalid(name, "missing")
                values[name] = data[name]
            for name in ("keeper_pid", "child_pid", "controller_epoch"):
                value = values[name]
                if value is None and name != "keeper_pid":
                    continue
                if type(value) is not int or value < (0 if name == "controller_epoch" else 1):
                    return invalid(name, value)
            for name in ("keeper_started", "child_started", "socket"):
                value = values[name]
                if value is None and name != "keeper_started":
                    continue
                if not isinstance(value, str) or not value.strip():
                    return invalid(name, value)
            name = "state"
            values["state"] = KeeperState(values["state"])
            name = "end_reason"
            if values["end_reason"] is not None:
                values["end_reason"] = EndReason(values["end_reason"])
            if (values["state"] != KeeperState.EXITED
                    and ((values["child_pid"] is None) != (values["child_started"] is None)
                         or (values["state"] == KeeperState.RUNNING and values["child_pid"] is None))):
                name = "child_started" if values["child_pid"] is not None else "child_pid"
                return invalid(name, values[name])
            return cls(**values)
        except (KeyError, TypeError, ValueError):
            return invalid(name, data.get(name))


def live(records: Mapping[str, KeeperRecord]) -> dict[str, bool]:
    starts = proc_tree._start_times([record.keeper_pid for record in records.values()])
    if starts is None:
        raise OSError("cannot read keeper start times")
    return {name: starts.get(record.keeper_pid) == record.keeper_started for name, record in records.items()}


def _recover(run_dir: Path, records_dir: Path) -> KeeperRecord | None:
    # The owner identity alone does not tie an agent record to a particular run.
    matches = []
    for path in records_dir.glob("*.json"):
        data = read_json(path)
        if data is None or data.get("run_dir") != str(run_dir.resolve()):
            continue
        if any(type(data.get(name)) is not int or data[name] < 1 for name in ("pid", "server_pid")):
            return None
        if any(not isinstance(data.get(name), str) or not data[name].strip()
               for name in ("started", "server_started")):
            return None
        if path.name != f"{data['pid']}.json":
            return None
        matches.append(KeeperRecord(data["server_pid"], data["server_started"], data["pid"], data["started"],
                                    KeeperState.RUNNING, None, None, None))
    return matches[0] if len(matches) == 1 else None


class Verdict(StrEnum):
    CANDIDATE = "candidate"
    END = "end"
    RELEASE = "release"


class Reason(StrEnum):
    NO_DETACH = "no_detach"
    EPOCH_MISMATCH = "epoch_mismatch"
    KEEPER_ENDED = "keeper_ended"
    CONTRACT_CHANGED = "contract_changed"
    NOT_HELD = "not_held"
    NO_RECORD = "no_record"
    LOG_SHORT = "log_short"
    NOT_ADOPTED = "not_adopted"
    NOT_ADOPTABLE = "not_adoptable"
    KEEPER_DEAD = "keeper_dead"
    BAD_FILES = "bad_files"


async def _running(pid: int, started: str) -> bool:
    starts = await asyncio.to_thread(proc_tree._start_times, [pid])
    if starts is None:
        raise OSError("cannot read kept run start times")
    return starts.get(pid) == started


def _reject_stale_owner(record: KeeperRecord, current: KeeperRecord | None) -> None:
    """On the loop, after the state file has been read, with no further await."""
    if proc_tree.spawns_fenced():
        raise OSError("the control plane is fenced")
    if (current is not None and record.controller_epoch is not None and current.controller_epoch is not None
            and current.controller_epoch > record.controller_epoch):
        raise OSError("a newer control plane holds the keeper")


async def _signal_keeper(record: KeeperRecord, sig: signal.Signals, run_dir: Path) -> None:
    # Read the state file off the loop, then recheck the fence and epoch on the loop
    # immediately before the signal. Nothing is awaited between that check and the signal.
    if await _running(record.keeper_pid, record.keeper_started):
        current = await asyncio.to_thread(KeeperRecord.read, run_dir / STATE)
        _reject_stale_owner(record, current)
        try:
            os.kill(record.keeper_pid, sig)
        except ProcessLookupError:
            pass


async def end_keeper(record: KeeperRecord, run_dir: Path) -> None:
    await _signal_keeper(record, signal.SIGTERM, run_dir)
    deadline = asyncio.get_running_loop().time() + 10
    while asyncio.get_running_loop().time() < deadline:
        # EXITED describes the child; the keeper still has to finish its own shutdown.
        if not await _running(record.keeper_pid, record.keeper_started):
            break
        await asyncio.sleep(0.1)
    await _end_child(record, run_dir)
    await _signal_keeper(record, signal.SIGKILL, run_dir)


async def _end_child(record: KeeperRecord, run_dir: Path) -> None:
    if record.child_pid is not None and record.child_started is not None:
        if await _running(record.child_pid, record.child_started):
            current = await asyncio.to_thread(KeeperRecord.read, run_dir / STATE)
            _reject_stale_owner(record, current)
            await proc_tree.end_orphan(record.child_pid, record.child_started, label=f"kept run {run_dir.name}")


@dataclass(frozen=True)
class Candidate:
    run_dir: Path
    run_id: str
    hold: RunHold
    record_id: int
    grant: dict | None


@dataclass
class StartScan:
    candidates: list[Candidate] = field(default_factory=list)
    ended: Counter[Reason] = field(default_factory=Counter)
    released: int = 0
    unidentified: int = 0
    finished_before_start: int = 0

    @property
    def record_ids(self) -> list[int]:
        return [candidate.record_id for candidate in self.candidates]


def _candidate_reason(path: Path, record: KeeperRecord, alive: bool, epoch: int,
                      manifest: dict | None, hold: Mapping | None, running: set[int]) -> Reason | None:
    if manifest is None or type(manifest.get("manifest_version")) is not int or manifest["manifest_version"] != 1:
        _invalid_file(path / MANIFEST, "manifest_version", (manifest or {}).get("manifest_version"))
        return Reason.BAD_FILES
    detach = read_json(path / DETACH)
    if detach is None:
        if (path / DETACH).exists():
            _invalid_file(path / DETACH, "json", "unreadable object")
            return Reason.BAD_FILES
        return Reason.NO_DETACH
    consumed = (detach.get("consumed") or {}).get("stdout") if isinstance(detach.get("consumed"), dict) else None
    for name, value, valid in (
        ("format", detach.get("format"), type(detach.get("format")) is int and detach["format"] == 1),
        ("epoch", detach.get("epoch"), type(detach.get("epoch")) is int and detach["epoch"] >= 0),
        ("consumed.stdout", consumed, type(consumed) is int and consumed >= 0),
        ("stdin_offset", detach.get("stdin_offset"),
         type(detach.get("stdin_offset")) is int and detach["stdin_offset"] >= 0),
        ("at", detach.get("at"), isinstance(detach.get("at"), str)),
    ):
        if not valid:
            _invalid_file(path / DETACH, name, value)
            return Reason.BAD_FILES
    if detach["epoch"] != record.controller_epoch or detach["epoch"] >= epoch:
        return Reason.EPOCH_MISMATCH
    if record.state == KeeperState.EXITED:
        if record.end_reason != EndReason.EXITED:
            return Reason.KEEPER_ENDED
    elif not alive:
        return Reason.KEEPER_DEAD
    try:
        if (path / STDOUT).stat().st_size < consumed:
            return Reason.LOG_SHORT
    except OSError:
        return Reason.LOG_SHORT
    from .. import components
    if manifest.get("adoption") != components.loaded_manifest().adoption:
        return Reason.CONTRACT_CHANGED
    if type(manifest.get("record_id")) is not int or manifest["record_id"] not in running:
        return Reason.NO_RECORD
    if hold is None:
        return Reason.NOT_HELD
    return None


# A run directory can get a late file while it is removed: a control plane that gave up its lock without proof of
# loss writes a detach record under a guard (``KeptRun.detach``) and may do so while its successor scans.
_REMOVE_ATTEMPTS = 3


def _remove_run_dir(path: Path) -> None:
    """Remove a run directory the scan has decided about; one that keeps getting new files is left for the next
    start's scan (logged), never a failed start."""
    for attempt in range(1, _REMOVE_ATTEMPTS + 1):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
            if attempt == _REMOVE_ATTEMPTS:
                logger.warning("kept run directory %s got new files while it was removed; leaving it for the next "
                               "start's scan", path)


def _scan_run_records(runs: Path, reserved_runs: Collection[str]) -> dict[Path, KeeperRecord | None] | None:
    if not runs.exists():
        return None
    return {
        path: KeeperRecord.read(path / STATE, diagnose=True)
        for path in sorted(runs.iterdir())
        if path.is_dir() and path.name not in reserved_runs
    }


def _read_grant(path: Path) -> tuple[dict | None, bool]:
    grant_path = path / GRANT
    return read_json(grant_path), grant_path.exists()


async def scan_at_start(runtime_root: Path, *, epoch: int | None = None,
                        resumable: Collection[str] = (), pool=None,
                        reserved_runs: Collection[str] = ()) -> StartScan:
    scan = StartScan()
    runs = runtime_root / RUNS_DIR
    records = await asyncio.to_thread(_scan_run_records, runs, reserved_runs)
    if records is None:
        return scan
    bad_files = {path for path, record in records.items() if record is None}
    for path in bad_files:
        records[path] = await asyncio.to_thread(_recover, path, runtime_root / proc_tree.RECORDS_DIR)
    # Finish the whole liveness preflight before ending keepers or deleting any directory.
    # Six 5-second ps timeouts plus backoff take at most about a minute.
    for attempt in range(1, 7):
        try:
            alive = await asyncio.to_thread(live, {path.name: record for path, record in records.items()
                                                 if record is not None})
            break
        except OSError as exc:
            logger.warning("cannot read keeper start times (attempt %d/6)", attempt)
            if attempt == 6:
                raise OSError(f"cannot read keeper start times after {attempt} tries") from exc
            await asyncio.sleep(2 ** (attempt - 1))
    manifests = {}
    if epoch is not None:
        for path in records:
            manifests[path] = await asyncio.to_thread(read_json, path / MANIFEST)
    holds = await plans.run_holds([path.name for path in records], pool=pool) if epoch is not None else {}
    ids = [data["record_id"] for data in manifests.values()
           if data is not None and type(data.get("record_id")) is int]
    running = set()
    completed = set()
    if ids:
        rows = await (pool or get_pool()).fetch(
            "SELECT id, status FROM llm_records WHERE id = ANY($1::bigint[])", ids)
        running = {row["id"] for row in rows if row.get("status", "running") == "running"}
        completed = {row["id"] for row in rows if row.get("status") == "completed"}
    verdicts = {}
    for path, record in records.items():
        if record is None:
            logger.error("cannot identify the keeper of %s; directory left in place and will be scanned again "
                         "at the next start", path)
            scan.unidentified += 1
        elif path in bad_files:
            verdicts[path] = (Verdict.END, Reason.BAD_FILES)
        elif epoch is not None:
            manifest = manifests[path]
            record_id = manifest.get("record_id") if isinstance(manifest, dict) else None
            # A run whose keeper exited cleanly and whose DB record is already completed finished
            # cleanly before/during handoff — release its leftover directory without flagging loss.
            if (type(record_id) is int and record_id in completed
                    and record.state == KeeperState.EXITED and record.end_reason == EndReason.EXITED
                    and record.controller_epoch is not None and record.controller_epoch < epoch):
                verdicts[path] = (Verdict.RELEASE, None)
                scan.finished_before_start += 1
                continue
            hold = holds.get(path.name)
            if hold is not None and hold["task_id"] not in resumable:
                hold = None
            reason = await asyncio.to_thread(
                _candidate_reason, path, record, alive[path.name], epoch, manifest, hold, running)
            grant, has_grant = await asyncio.to_thread(_read_grant, path)
            if reason is None and (manifest.get("room_seat") or has_grant):
                from .ops.room import validate_grant

                try:
                    validate_grant(grant, run_id=path.name, task_id=hold["task_id"])
                except ValueError as exc:
                    _invalid_file(path / GRANT, "validation", str(exc))
                    reason = Reason.BAD_FILES
            if reason is None:
                role = AgentType.WORKER if hold["status"] == "dispatched" else AgentType.REVIEWER
                scan.candidates.append(Candidate(path, path.name, RunHold(hold["task_id"], hold["id"], role),
                                                 manifest["record_id"], grant))
                verdicts[path] = (Verdict.CANDIDATE, None)
            else:
                verdicts[path] = (Verdict.END, reason)
        elif record.state == KeeperState.EXITED or not alive[path.name]:
            verdicts[path] = (Verdict.RELEASE, Reason.KEEPER_DEAD)
        else:
            verdicts[path] = (Verdict.END, Reason.NOT_ADOPTABLE)
    # Ending a keeper can rewrite its state; retain the rejected bytes before signalling it.
    unpreserved = set()
    for path in records:
        if path in bad_files or verdicts.get(path, (None, None))[1] == Reason.BAD_FILES:
            try:
                await asyncio.to_thread(_quarantine, path, runtime_root)
            except OSError:
                logger.warning("could not preserve rejected kept run=%s; leaving its directory in place",
                               path.name, exc_info=True)
                unpreserved.add(path)
    await asyncio.gather(*((end_keeper(records[path], path) if verdict == Verdict.END
                            else _end_child(records[path], path)) for path, (verdict, _) in verdicts.items()
                            if verdict != Verdict.CANDIDATE))
    for path, (verdict, reason) in verdicts.items():
        if verdict == Verdict.CANDIDATE:
            continue
        if path not in unpreserved:
            await asyncio.to_thread(_remove_run_dir, path)
        if verdict == Verdict.END:
            scan.ended[reason] += 1
        else:
            scan.released += 1
    logger.info("kept runs at start ended=%s released=%d unidentified=%d candidates=%d",
                {reason.value: count for reason, count in scan.ended.items()}, scan.released,
                scan.unidentified, len(scan.candidates))
    return scan
