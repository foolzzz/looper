"""Ending an agent process together with every process it started.

Looper starts each agent process (Claude Code, Codex, OMP) in a session of
its own (``start_new_session=True``), so the children it starts share its
process group. Some start a group of their own: Codex runs each shell
command in one. Once a process dies its children are re-parented, and
nothing links them to the agent any more. So ``end`` reads the agent's tree
from one ``ps`` snapshot before it sends any signal: the agent, every
process whose parent is in the tree, and every member of a group the agent
or one of them leads. It sends SIGTERM to those groups (and to the tree's
processes outside them), waits up to ``TERM_GRACE_SEC`` for them to exit,
sends SIGKILL to what is left, waits up to ``REAP_SEC`` for those processes
to exit and reaps the agent. A stop that first lets
the agent exit on its own records the tree before it asks (``begin_end``) and
hands it to ``end``.

Every stop, kill, timeout and spend-cap path of the Workers, the Reviewers
and the resident Manager and Planner sessions ends its process this way, as
does server shutdown.

Agents no longer share the server's process group, so nothing ends them when
the server itself dies (SIGKILL, a crash). Each agent process is started
through ``spawn``, which records its pid and start time, and the server that
started it, under the runtime root (``RECORDS_DIR``) until it is reaped. At
the next start ``sweep`` ends the tree of every recorded agent still running
with the same start time, so a reused pid is never touched; a record whose
server still runs is left alone.
"""

from __future__ import annotations

import asyncio
import ctypes
import errno
import json
import logging
import os
import signal
import subprocess
import sys

from . import dsh_key_handoff
import threading
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol

from .. import child_env
from . import thread_spawn

logger = logging.getLogger(__name__)

TERM_GRACE_SEC = 3.0  # how long the tree has to exit after SIGTERM before what is left is killed
REAP_SEC = 2.0  # how long the agent has to be reaped after SIGKILL before ``end`` gives up waiting
_REFRESH_MIN_SEC = 0.1
_POLL_SEC = 0.05
_PS_TIMEOUT_SEC = 5.0
_TREE_IDLE_SEC = 5.0
_TREE_IDLE_INTERVAL_SEC = 5.0
RECORDS_DIR = Path(".local") / "agent-processes"  # under the runtime root: one ``<pid>.json`` per running agent

# Set by ``sweep``: where this server records its agents, and the server (pid, start time) each record names.
_records: Path | None = None
_server: tuple[int, str] | None = None
_owner_run_dir: Path | None = None
_recorded: dict[int, tuple[Path, str]] = {}
_ending: set[int] = set()
_forgetting: set[asyncio.Task[None]] = set()
_spawns_fenced = False
_lease_uncertain = False
_spawning: set[asyncio.Future[None]] = set()
_owned: set[asyncio.subprocess.Process] = set()  # also retains agents whose durable record could not be written

# pid -> (ppid, pgid) of every live process; a zombie has exited already and is left out.
Table = dict[int, tuple[int, int]]
# pid -> pgid of the processes of one agent's tree.
Tree = dict[int, int]


def _snapshot() -> Table | None:
    """Every live process, from one ``ps``; None when ``ps`` fails."""
    try:
        listed = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,stat="], capture_output=True, text=True,
                                timeout=_PS_TIMEOUT_SEC, check=False, env=child_env.inherited())
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("cannot list processes; ending only the tree already known: %s", exc)
        return None
    if listed.returncode != 0:
        logger.warning("cannot list processes (exit code %s); ending only the tree already known", listed.returncode)
        return None
    table: Table = {}
    for line in listed.stdout.splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[3].startswith("Z"):
            continue
        try:
            table[int(fields[0])] = (int(fields[1]), int(fields[2]))
        except ValueError:
            continue
    if not table:
        logger.warning("ps listed no live processes; only the agent's own group can be reached")
    return table


class _Agent(Protocol):
    pid: int

    @property
    def returncode(self) -> int | None: ...

    def send_signal(self, sig: int) -> None: ...


class _Orphan:
    """A previous server's process, signalled by pid and never reaped. A start-time check just before SIGTERM
    and SIGKILL limits the pid-reuse window to one identity lookup."""

    returncode = None

    def __init__(self, pid: int, started: str | None = None) -> None:
        self.pid = pid
        self.started = started

    def send_signal(self, sig: int) -> None:
        os.kill(self.pid, sig)


def _tree(process: _Agent, table: Table | None, known: Tree, *, skip: frozenset[int] = frozenset()) -> Tree:
    """The processes of ``process``'s tree that ``table`` lists: the agent, every process whose parent is in the
    tree, every member of a group the agent or one of them leads, and each of ``known`` still in its group.
    A pid in ``skip`` contributes neither its children nor its group."""
    table = table or {}
    root = process.pid
    children: defaultdict[int, list[int]] = defaultdict(list)
    members: defaultdict[int, list[int]] = defaultdict(list)
    for pid, (ppid, pgid) in table.items():
        children[ppid].append(pid)
        members[pgid].append(pid)
    own_pid, own_group = os.getpid(), os.getpgrp()
    tree: Tree = {}
    groups: set[int] = set()
    pending = [root, *(pid for pid, pgid in known.items() if pid in table and table[pid][1] == pgid)]

    def add_group(pgid: int) -> None:
        if pgid != own_group and pgid not in groups:
            groups.add(pgid)
            pending.extend(members[pgid])

    if root not in skip:
        add_group(root)  # the agent leads its group, whose members stay its own once it has exited
    while pending:
        pid = pending.pop()
        if pid in skip or pid in tree or pid not in table or pid == own_pid:
            continue
        tree[pid] = pgid = table[pid][1]
        pending.extend(children[pid])
        if pgid == pid:
            add_group(pid)
    if not table and process.returncode is None and root not in skip:
        try:  # without a listing, the agent and its own group are all that can be reached
            tree[root] = os.getpgid(root)
        except ProcessLookupError:
            pass
    return tree


def _signal(process: _Agent, tree: Tree, sig: int) -> None:
    """Send ``sig`` to every group a process of ``tree`` leads and to the tree's other processes."""
    leaders = {pgid for pid, pgid in tree.items() if pid == pgid} - {os.getpgrp()}
    for pgid in leaders:
        _send(os.killpg, pgid, sig)
    for pid, pgid in tree.items():
        if pgid not in leaders and pid != process.pid:
            _send(os.kill, pid, sig)
    # The agent itself through asyncio, which knows whether it was reaped, unless its group got the signal.
    if process.pid in tree and tree[process.pid] not in leaders and process.returncode is None:
        try:
            process.send_signal(sig)
        except (ProcessLookupError, PermissionError):
            pass


def _send(send: Callable[[int, int], None], target: int, sig: int) -> None:
    try:
        send(target, sig)
    except (ProcessLookupError, PermissionError):
        pass  # it exited already


def tree_of(process: asyncio.subprocess.Process) -> Tree:
    """``process``'s tree now, for ``end`` once the process may have exited and its children been re-parented."""
    return _tree(process, _snapshot(), {})


DEFAULT_MAX_DESCENDANTS = 256


def count_descendants(root_pid: int, *, table: Table | None = None) -> int:
    """Count live descendants (children, grandchildren, and group members) under ``root_pid``, excluding ``root_pid``."""
    if isinstance(root_pid, bool) or not isinstance(root_pid, int) or root_pid <= 0:
        return 0
    snapshot = _snapshot() if table is None else table
    if not snapshot or root_pid not in snapshot:
        return 0
    tree = _tree(_Orphan(root_pid), snapshot, {})
    return sum(1 for pid in tree if pid != root_pid)


class ProcessStormGuard:
    """Circuit breaker that detects runaway fork/child storms under a root process."""

    def __init__(
        self,
        max_descendants: int = DEFAULT_MAX_DESCENDANTS,
        *,
        counter: Callable[[int], int] | None = None,
    ) -> None:
        if isinstance(max_descendants, bool) or not isinstance(max_descendants, int) or max_descendants < 1:
            raise ValueError("max_descendants must be a positive integer")
        self.max_descendants = max_descendants
        self._counter = counter or count_descendants

    def check(self, root_pid: int) -> tuple[bool, int]:
        """Return ``(tripped, count)`` where ``tripped`` is True iff ``count > max_descendants``."""
        if isinstance(root_pid, bool) or not isinstance(root_pid, int) or root_pid <= 0:
            return False, 0
        count = int(self._counter(root_pid))
        return count > self.max_descendants, count


def tree_rss_bytes(pid: int) -> int:
    """RSS of ``pid`` and its tree, in bytes.

    ``ps`` reports ``rss`` in kibibytes. The tree is the same walk ``end`` uses.
    An unreadable snapshot or an exited pid is 0, so a caller can tell a missing
    reading from a measured one.
    """
    table = _snapshot()
    if not table or pid not in table:
        return 0
    tree = _tree(_Orphan(pid), table, {})
    if not tree:
        return 0
    argv = ["ps", "-o", "pid=,rss="]
    for item in tree:
        argv.extend(["-p", str(item)])
    try:
        listed = subprocess.run(
            argv, capture_output=True, text=True, timeout=_PS_TIMEOUT_SEC, check=False,
            env=child_env.inherited(),
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    if listed.returncode != 0:
        return 0
    total = 0
    for line in listed.stdout.splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        try:
            total += int(fields[1]) * 1024
        except ValueError:
            continue
    return total


async def begin_end(process: asyncio.subprocess.Process) -> Tree:
    """Take and record the tree before asking the agent to exit; keep its record until ``end`` finishes."""
    # The reaper may run while the process table is read off the loop.
    if process.pid in _recorded:
        _ending.add(process.pid)
    tree = await asyncio.to_thread(tree_of, process)
    if process.pid in _recorded:
        await _record_tree(process.pid, tree)
    return tree


async def _record_tree(pid: int, tree: Tree) -> None:
    entry = _recorded.get(pid)
    if entry is None:  # forgotten meanwhile (reaped, or ended by another caller): its record is gone on purpose
        return
    path, started = entry
    starts = await asyncio.to_thread(_start_times, tree)
    if starts is None:
        logger.warning("cannot read start times for agent pid %s; keeping its recorded tree", pid)
        return
    assert _server is not None
    await asyncio.to_thread(_write_record, path.parent, pid, started, _server, tree=starts, run_dir=_owner_run_dir)


async def end(process: asyncio.subprocess.Process, *, label: str, known: Tree | None = None) -> None:
    """End ``process`` and its tree: SIGTERM, then SIGKILL for what is still running after ``TERM_GRACE_SEC``;
    ``process`` is reaped. ``known`` is its tree as ``begin_end`` took it earlier. Processes that appear during the
    grace period get SIGTERM too, and a cancelled wait kills the rest at once."""
    try:
        await _end(process, label=label, known=known or {})
    finally:
        # A cancelled end sends SIGKILL too; reap it before the cancellation escapes.
        await _reap(process, label)


async def end_orphan(pid: int, started: str, *, label: str) -> None:
    """End an orphan's tree, checking its start time before signalling its pid."""
    await _end(_Orphan(pid, started), label=label, known={})


async def _reap(process: Any, label: str) -> None:
    """Wait for the killed agent, for at most ``REAP_SEC``: a turn never hangs on a process that will not be reaped."""
    try:
        await asyncio.wait_for(process.wait(), REAP_SEC)
    except asyncio.TimeoutError:
        logger.warning("%s: pid %s was not reaped within %.1f s of SIGKILL", label, process.pid, REAP_SEC)


async def _end(process: _Agent, *, label: str, known: Tree, exclude: frozenset[int] = frozenset()) -> None:
    """End the tree, recording it so the next start can finish an end cut short by the server's exit. Processes
    in ``exclude`` are never signalled."""
    recorded = _recorded.get(process.pid)
    if recorded is not None:
        path, started = recorded
        _ending.add(process.pid)
    snapshot_failed = False

    def members(table: Table | None, known: Tree) -> Tree:
        nonlocal snapshot_failed
        snapshot_failed = table is None
        if table is None:
            # A failed listing says nothing about survivors. Keep the pre-stop tree, but never the reaped pid.
            skip = exclude | ({process.pid} if process.returncode is not None else set())
            return {pid: pgid for pid, pgid in known.items() if pid not in skip} | _tree(
                process, table, {}, skip=skip)
        if process.returncode is not None:
            # A reaped pid in the listing belongs to someone else. Discover only the old group's survivors
            # when its leader is absent, or follow members already observed before that pid was reused.
            if process.pid not in table and process.pid not in exclude:
                known = {**known, **{pid: pgid for pid, (_, pgid) in table.items() if pgid == process.pid}}
            return _tree(process, table, known, skip=exclude | {process.pid})
        return _tree(process, table, known, skip=exclude)

    async def signal_tree(tree: Tree, sig: int) -> None:
        if process.returncode is not None:
            table = await asyncio.to_thread(_snapshot)
            # Never signal the reaped pid or its group directly. Confirm old group members when ps works;
            # on lookup failure retain the members observed before the stop, rather than abandoning them.
            tree = {pid: pgid for pid, pgid in tree.items() if pid != process.pid
                    and (table is None or pgid != process.pid or (pid in table and table[pid][1] == pgid))}
        _signal(process, tree, sig)

    seen = dict(known)
    alive = dict(seen)
    orphan_starts: dict[int, str] = {}
    try:
        # Bulk stops must not serialize blocking ps calls on the server's event loop.
        seen = members(await asyncio.to_thread(_snapshot), known)
        alive = dict(seen)
        if recorded is not None and not (snapshot_failed and not seen):
            await _record_tree(process.pid, seen)
        if alive:
            if isinstance(process, _Orphan) and process.started is not None:
                if await asyncio.to_thread(_start_time, process.pid) != process.started:
                    logger.warning("%s: pid %s was reused; leaving it alone", label, process.pid)
                    alive = {}
                    return
                orphan_starts.update(await asyncio.to_thread(_start_times, alive) or {})
            await signal_tree(alive, signal.SIGTERM)
        deadline = time.monotonic() + TERM_GRACE_SEC
        while alive and time.monotonic() < deadline:
            await asyncio.sleep(_POLL_SEC)
            alive = members(await asyncio.to_thread(_snapshot), seen)
            if fresh := {pid: pgid for pid, pgid in alive.items() if pid not in seen}:
                seen.update(fresh)
                if isinstance(process, _Orphan) and process.started is not None:
                    orphan_starts.update(await asyncio.to_thread(_start_times, fresh) or {})
                if recorded is not None:
                    await _record_tree(process.pid, seen)
                await signal_tree(fresh, signal.SIGTERM)
    except BaseException:
        alive = members(_snapshot(), seen)
        raise
    finally:
        if alive:
            if isinstance(process, _Orphan) and process.started is not None:
                started_now = await asyncio.to_thread(_start_time, process.pid)
                if started_now is not None and started_now != process.started:
                    logger.warning("%s: pid %s was reused; leaving it alone", label, process.pid)
                table = await asyncio.to_thread(_snapshot) or {}
                current = await asyncio.to_thread(_start_times, alive) or {}
                alive = {pid: pgid for pid, pgid in alive.items()
                         if pid in table and table[pid][1] == pgid == seen.get(pid) and pid in orphan_starts
                         and current.get(pid) == orphan_starts[pid]
                         and (pid != process.pid or started_now == process.started)}
                # The agent may be gone or reused. Kill confirmed survivors individually: a group
                # signal could also hit an unrelated replacement or a member we never observed.
                for pid in alive:
                    _send(os.kill, pid, signal.SIGKILL)
            else:
                await signal_tree(alive, signal.SIGKILL)
            # SIGKILL being sent (or the agent being reaped) does not mean its descendants have exited.
            # Wait for the processes we signalled, without expanding the tree or signalling it again.
            pending = dict(alive)
            deadline = time.monotonic() + REAP_SEC
            while pending and time.monotonic() < deadline:
                table = await asyncio.to_thread(_snapshot)
                if table is not None:
                    pending = {pid: pgid for pid, pgid in pending.items()
                               if pid in table and table[pid][1] == pgid}
                if pending:
                    await asyncio.sleep(min(_POLL_SEC, max(0, deadline - time.monotonic())))
            if pending:
                logger.warning("%s: processes still running %.1f s after SIGKILL: %s",
                               label, REAP_SEC, sorted(pending))
        logger.info("%s: ended the process tree of pid %s: %d found, %d exited on SIGTERM, %d killed",
                    label, process.pid, len(seen), len(seen) - len(alive), len(alive))
        _ending.discard(process.pid)
        if recorded is not None and process.returncode is not None and not (snapshot_failed and not seen):
            # Forget the pid before the threaded removal: nothing may read ``_recorded`` for it after an await
            # that separates it from this decision.
            _recorded.pop(process.pid, None)
            await asyncio.to_thread(_drop_record, path, started)


def fence_spawns() -> None:
    """Refuse new agents immediately after the control plane loses its lock."""
    global _spawns_fenced
    _spawns_fenced = True


def set_lease_uncertain(uncertain: bool) -> None:
    """Temporarily refuse agents without changing the terminal ownership fence."""
    global _lease_uncertain
    _lease_uncertain = uncertain


def spawns_fenced() -> bool:
    """Whether ownership is lost or uncertain, preventing new agents."""
    return _spawns_fenced or _lease_uncertain


async def end_owned(*, deadline: float) -> None:
    """Wait for in-flight spawns, then end this server's agents within the same ``deadline`` seconds.

    Recheck each agent's identity before signalling, as the startup sweep does. Any record whose end
    cannot finish stays for that sweep; the caller is about to exit and must not wait beyond its deadline.
    """
    loop = asyncio.get_running_loop()
    expires = loop.time() + max(0, deadline)
    if _spawning:
        _, pending = await asyncio.wait(list(_spawning), timeout=max(0, expires - loop.time()))
        if pending:
            logger.warning("control-plane exit deadline reached with %d spawns still in flight", len(pending))

    async def end_agent(process: _Orphan | asyncio.subprocess.Process) -> None:
        try:
            if isinstance(process, _Orphan):
                await _end(process, label=f"owned agent {process.pid}", known={})
            else:
                await end(process, label=f"owned agent {process.pid}")
        except Exception:
            logger.exception("cannot end owned agent %s; keeping any record for the next sweep", process.pid)

    recorded = dict(_recorded)
    tasks = [asyncio.create_task(end_agent(_Orphan(pid, started))) for pid, (_, started) in recorded.items()]
    tasks.extend(asyncio.create_task(end_agent(process))
                 for process in list(_owned) if process.pid not in recorded)
    if not tasks:
        return
    try:
        await asyncio.wait(tasks, timeout=max(0, expires - loop.time()))
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()  # _end sends SIGKILL too, but its reap grace must not extend this deadline.


# --- Recording agents for the next server's sweep ---


class _ProcBsdInfo(ctypes.Structure):
    """Darwin's proc_bsdinfo (sys/proc_info.h), for PROC_PIDTBSDINFO."""

    _fields_ = [
        (name, ctypes.c_uint32) for name in (
            "pbi_flags", "pbi_status", "pbi_xstatus", "pbi_pid", "pbi_ppid", "pbi_uid", "pbi_gid",
            "pbi_ruid", "pbi_rgid", "pbi_svuid", "pbi_svgid", "rfu_1")
    ] + [
        ("pbi_comm", ctypes.c_char * 16), ("pbi_name", ctypes.c_char * 32),
        ("pbi_nfiles", ctypes.c_uint32), ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32), ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32), ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64), ("pbi_start_tvusec", ctypes.c_uint64),
    ]


@lru_cache(maxsize=1)
def _proc_pidinfo() -> Any:
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    read = libproc.proc_pidinfo
    read.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    read.restype = ctypes.c_int
    return read


def _native_start_times(pids: Iterable[int]) -> dict[int, str] | None:
    """Read Darwin identities without a child; None asks the caller to use ps instead.

    Linux and other platforms retain ps. An exited pid is absent, rather than a failed lookup.
    """
    if sys.platform != "darwin":
        return None
    try:
        read = _proc_pidinfo()
        started = {}
        for pid in pids:
            info = _ProcBsdInfo()
            ctypes.set_errno(0)
            size = read(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info))  # PROC_PIDTBSDINFO
            if size != ctypes.sizeof(info):
                if size <= 0 and ctypes.get_errno() == errno.ESRCH:
                    continue
                return None
            # Match the existing whitespace-normalized LC_ALL=C, TZ=UTC ps identity. strftime's
            # day/month names depend on the server's locale, so spell them out explicitly.
            date = time.gmtime(info.pbi_start_tvsec)
            weekday = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")[date.tm_wday]
            month = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")[date.tm_mon - 1]
            started[pid] = (f"{weekday} {month} {date.tm_mday} "
                            f"{date.tm_hour:02}:{date.tm_min:02}:{date.tm_sec:02} {date.tm_year}")
        return started
    except (OSError, AttributeError, OverflowError, ValueError):
        return None


def _start_time(pid: int) -> str | None:
    """When ``pid`` started, as ``ps -o lstart=`` prints it in UTC; None when no such process runs."""
    native = _native_start_times([pid])
    if native is not None:
        return native.get(pid)
    try:
        listed = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                                timeout=_PS_TIMEOUT_SEC, check=False, env={**child_env.inherited(), "LC_ALL": "C", "TZ": "UTC"})
    except (OSError, subprocess.SubprocessError):
        return None
    return " ".join(listed.stdout.split()) or None


def _start_times(pids: Iterable[int]) -> dict[int, str] | None:
    """The start times ``ps`` lists for ``pids``, in UTC; None when ``ps`` fails."""
    pids = list(pids)
    if not pids:
        return {}
    native = _native_start_times(pids)
    if native is not None:
        return native
    selected = ",".join(map(str, pids))
    try:
        listed = subprocess.run(["ps", "-o", "pid=,lstart=", "-p", selected], capture_output=True, text=True,
                                timeout=_PS_TIMEOUT_SEC, check=False, env={**child_env.inherited(), "LC_ALL": "C", "TZ": "UTC"})
    except (OSError, subprocess.SubprocessError):
        return None
    if listed.returncode != 0 and not (listed.returncode == 1 and not listed.stdout.strip()
                                       and not (listed.stderr or "").strip()):
        return None
    started: dict[int, str] = {}
    for line in listed.stdout.splitlines():
        fields = line.split(maxsplit=1)
        if len(fields) != 2:
            continue
        try:
            started[int(fields[0])] = " ".join(fields[1].split())
        except ValueError:
            continue
    return started


def _write_record(
    directory: Path, pid: int, started: str, server: tuple[int, str], tree: dict[int, str] | None = None,
    *, run_dir: Path | None = None,
) -> Path:
    """Record agent ``pid``, started at ``started``, as started by ``server`` (its pid and start time)."""
    path = directory / f"{pid}.json"
    record: dict[str, Any] = {"pid": pid, "started": started, "server_pid": server[0], "server_started": server[1]}
    if run_dir is not None:
        record["run_dir"] = str(run_dir)
    if tree is not None:
        record["tree"] = [{"pid": p, "started": s} for p, s in tree.items()]
    _replace_atomically(path, json.dumps(record) + "\n")
    return path


def _replace_atomically(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` so a reader sees the old or the new content, never an empty or partial file.

    The text goes to a uniquely named temp file in the same directory (same
    file system, so ``os.replace`` is atomic; the name does not end in
    ``.json``, so a sweep never takes it for a record), then replaces the
    record. No fsync: a record only has to survive a process crash, not power
    loss; after power loss the agents it names are gone too. A failed write
    leaves no temp file behind. An existing record keeps its permissions and
    its owner and group; when the owner cannot be set, that record is rewritten
    in place (the owner stays, atomicity is given up). The mode semantics match
    ``file_io._write_atomic`` with ``mode=None``, the function this one is to be
    unified with.
    """
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp")
    try:
        # 0o666 before the umask, as write_text creates the file.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        in_place = False
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            try:  # the replacement is a new inode: carry the existing record's mode and owner over
                original = os.stat(path)
            except FileNotFoundError:
                original = None  # a new record keeps the mode and owner a plain write gives it
            if original is not None:
                os.fchmod(handle.fileno(), original.st_mode & 0o7777)
                created = os.fstat(handle.fileno())
                if (created.st_uid, created.st_gid) != (original.st_uid, original.st_gid):
                    try:
                        os.fchown(handle.fileno(), original.st_uid, original.st_gid)
                    except PermissionError:
                        in_place = True  # may not set the owner: keep the owner, give up atomicity
        if in_place:
            logger.warning("cannot keep the owner of agent record %s on an atomic replace; rewriting it in place", path)
            path.write_text(text, encoding="utf-8")
        else:
            os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _drop_record(path: Path, started: str | None) -> None:
    """Remove the record at ``path`` unless it now names another agent (a reused pid); runs off the loop."""
    try:
        if json.loads(path.read_text(encoding="utf-8")).get("started") == started:  # not a later agent's pid
            path.unlink()
    except (OSError, ValueError):
        pass


def _refuse_if_fenced() -> None:
    """Refuse a new agent while the control plane has lost its lock or is unsure of it. Reads two flags only, so the
    spawn thread runs it too, right before the fork: a fence set while a start is on its way there stops it."""
    if _spawns_fenced:
        raise RuntimeError("the control plane lost its lock; no new agents")
    if _lease_uncertain:
        raise RuntimeError("the control plane lock is uncertain; no new agents")


async def _start_process(*argv: str, **kwargs: Any) -> asyncio.subprocess.Process:
    """The one place an agent process is created: fork/exec runs on a worker thread, not on the loop thread.
    Tests that stand in for the launch replace this."""
    return await thread_spawn.start(*argv, before_fork=_refuse_if_fenced, **kwargs)


async def spawn(*argv: str, env: Mapping[str, str] | None = None, **kwargs: Any) -> asyncio.subprocess.Process:
    """Start an agent process in a session of its own, so its children share its process group, and record it
    until it is reaped (once ``sweep`` has run). Without ``env``, start with ``child_env.inherited()``.

    A provider-key handoff in ``env`` is dropped if this launch ends before it is taken. A launch that
    already took the key makes that drop a no-op, and a later expiry of the same token does nothing.
    """
    try:
        _refuse_if_fenced()
        loop = asyncio.get_running_loop()
        spawning = loop.create_future()
        _spawning.add(spawning)  # No await between the fence check and registering this spawn.
        read_fd: int | None = None
        try:
            child = child_env.inherited() if env is None else dict(env)
            child, read_fd = dsh_key_handoff.take(child)
            forwarded = dict(kwargs)
            if read_fd is not None:
                forwarded["pass_fds"] = tuple(forwarded.get("pass_fds") or ()) + (read_fd,)
            process = await _start_process(*argv, env=child, start_new_session=True, **forwarded)
            if read_fd is not None:
                os.close(read_fd)
                read_fd = None
            _owned.add(process)
            path, started, writing = None, None, None
            try:
                if _records is not None and _server is not None:
                    if (started := await asyncio.to_thread(_start_time, process.pid)) is None:
                        logger.warning("cannot read the start time of agent pid %s; it is not recorded for the next sweep",
                                       process.pid)
                    else:
                        try:
                            # Off the loop, but spawn returns only once the record exists. Shielded, so a cancel that
                            # arrives mid-write still finds out below whether the file landed.
                            writing = asyncio.ensure_future(asyncio.to_thread(
                                _write_record, _records, process.pid, started, _server, run_dir=_owner_run_dir))
                            path = await asyncio.shield(writing)
                        except OSError as exc:
                            logger.warning("cannot record agent pid %s for the next sweep: %s", process.pid, exc)
                        else:
                            _recorded[process.pid] = (path, started)
            except asyncio.CancelledError:
                # The caller has not received the handle yet and cannot clean it up.
                await end(process, label="cancelled agent spawn")
                if writing is not None:  # the record of a process that was just ended must not outlive it
                    landed, = await asyncio.gather(writing, return_exceptions=True)
                    if isinstance(landed, Path):
                        await asyncio.shield(asyncio.to_thread(_drop_record, landed, started))
                raise
            finally:
                forget = loop.create_task(_forget(process, path, started))
                _forgetting.add(forget)
                forget.add_done_callback(_forgetting.discard)
            return process  # A fence set during creation must not prevent recording this process.
        finally:
            if read_fd is not None:
                os.close(read_fd)
            _spawning.discard(spawning)
            spawning.set_result(None)

    finally:
        dsh_key_handoff.discard(env)

async def _forget(process: asyncio.subprocess.Process, path: Path | None, started: str | None) -> None:
    await process.wait()
    _owned.discard(process)
    if path is None:
        return
    if process.pid in _ending:
        return
    # Forget the pid on the loop before the threaded removal yields it: an ``end`` that arrives meanwhile must
    # find the agent unrecorded (the record is going away anyway) rather than read ``_recorded`` after the pop.
    _recorded.pop(process.pid, None)
    await asyncio.to_thread(_drop_record, path, started)


def own_records(runtime_root: Path, *, run_dir: Path | None = None) -> None:
    """Record agents for a process that owns agents but is not a server, without sweeping.

    ``spawn`` records this process as owner. A server's ``sweep`` leaves its
    agents alone while it lives, and ends them once their owner is gone.
    """
    global _records, _server, _owner_run_dir
    directory = runtime_root / RECORDS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    started = _start_time(os.getpid())
    if started is None:
        raise RuntimeError("cannot read this owner's start time")
    _records, _server = directory, (os.getpid(), started)
    _owner_run_dir = run_dir.resolve() if run_dir is not None else None


_REREAD_DELAY_SEC = 0.2
# A temp file older than this belongs to a writer that died between write and replace.
_STALE_TMP_SEC = 300.0


def _parse_record(path: Path) -> dict[str, Any] | None:
    """The record at ``path``, or None when it is empty, not JSON or not an object; a missing file raises."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def _prepare_sweep_dir(directory: Path) -> list[Path]:
    """Create the records directory, remove stale temp files, and list record files."""
    directory.mkdir(parents=True, exist_ok=True)
    for leftover in directory.glob(".*.tmp"):
        try:
            if time.time() - leftover.stat().st_mtime > _STALE_TMP_SEC:
                leftover.unlink(missing_ok=True)
        except OSError:
            pass
    return sorted(directory.glob("*.json"))


def _unlink_missing_ok(path: Path) -> None:
    path.unlink(missing_ok=True)


async def sweep(runtime_root: Path) -> None:
    """End what agents of a previous server on ``runtime_root`` left running, then record this server's agents.

    A record names an agent's pid and start time and the server that started
    it. One whose server still runs (another server on this runtime root) is
    left alone. Otherwise its agent's tree is ended before the record is
    removed, when its pid still runs with the same start time: the same process,
    orphaned by a server that crashed or was killed. A pid that no longer
    runs, or that now belongs to another process, is left alone. A record also
    lists the tree an end was ending, so a server that exited in the middle
    of an end has the rest ended at the next start.
    """
    global _records, _server, _owner_run_dir
    _owner_run_dir = None
    directory = runtime_root / RECORDS_DIR
    paths = await asyncio.to_thread(_prepare_sweep_dir, directory)
    own_start = await asyncio.to_thread(_start_time, os.getpid())
    _records, _server = (directory, (os.getpid(), own_start)) if own_start else (None, None)
    if own_start is None:
        logger.warning("cannot read this server's start time; its agents are not recorded for the next sweep")
    servers: dict[tuple[int, str], bool] = {}  # whether each (pid, start time) still runs
    orphans: list[int] = []
    ends: dict[Path, list[tuple[_Orphan, str]]] = {}
    keep: set[Path] = set()
    for path in paths:
        try:
            record = await asyncio.to_thread(_parse_record, path)
            if record is None:  # unreadable: a writer may be replacing it, so look once more before judging
                await asyncio.sleep(_REREAD_DELAY_SEC)
                record = await asyncio.to_thread(_parse_record, path)
            if record is None:
                raise ValueError("unreadable")
            pid, started = int(record["pid"]), str(record["started"])
            server = (int(record["server_pid"]), str(record["server_started"]))
        except FileNotFoundError:
            continue  # removed meanwhile
        except (OSError, ValueError, KeyError, TypeError):
            logger.warning("removing the unreadable agent record %s", path.name)
            await asyncio.to_thread(_unlink_missing_ok, path)
            continue
        if server != _server:
            if server not in servers:
                servers[server] = await asyncio.to_thread(_start_time, server[0]) == server[1]
            if servers[server]:
                continue  # its server runs: the agent is that server's to end
        agents: list[tuple[_Orphan, str]] = []
        if await asyncio.to_thread(_start_time, pid) == started:
            orphans.append(pid)
            agents.append((_Orphan(pid, started), f"orphaned agent {pid}"))
        try:
            tree = {int(entry["pid"]): str(entry["started"]) for entry in record.get("tree", [])}
        except (ValueError, KeyError, TypeError):
            tree = {}
        current = await asyncio.to_thread(_start_times, tree)
        if current is None:
            logger.warning("cannot read start times for agent record %s; keeping it for the next sweep", path.name)
            keep.add(path)
        else:
            agents.extend((_Orphan(p, start), f"orphaned process {p} of agent {pid}")
                          for p, start in tree.items() if current.get(p) == start
                          and not (p == pid and pid in orphans))
        if agents:
            ends[path] = agents
        elif path not in keep:
            await asyncio.to_thread(_unlink_missing_ok, path)
    if orphans:
        logger.warning("ending %d agent(s) a previous server left running: pid %s", len(orphans),
                       ", ".join(map(str, orphans)))

    async def end_record(path: Path, agents: list[tuple[_Orphan, str]]) -> None:
        await asyncio.gather(*(_end(agent, label=label, known={}) for agent, label in agents))
        if path not in keep:
            await asyncio.to_thread(_unlink_missing_ok, path)

    await asyncio.gather(*(end_record(path, agents) for path, agents in ends.items()))


# The sample ticker ends no process, so a stop waits this long and then cancels again: the same
# interval as a service stop. The number is copied here. This module is loaded by the per-run
# keeper, which must not import the supervisor (that imports the bus and message types).
_TICKER_STOP_AGAIN_SEC = 1.0


async def _cancel_ticker(task: asyncio.Task[Any] | None) -> None:
    """Cancel one ticker and wait for it, cancelling again while it runs.

    A task can lose a cancellation when ``asyncio.wait_for`` returns as the cancel arrives
    (Python 3.11). A failure other than cancellation is retrieved and not raised. The caller's
    own cancellation still propagates: ``asyncio.wait`` does not treat it as the ticker's.
    A ticker that is already cancelling is waited out for one interval before another cancel,
    the same as ``supervisor.cancel_and_wait``: a second cancel at once would cut its cleanup.
    The loop is copied here so the per-run keeper does not import the supervisor.
    """
    if task is None:
        return
    first = True
    while not task.done():
        if not (first and task.cancelling()):
            task.cancel()
        first = False
        await asyncio.wait({task}, timeout=_TICKER_STOP_AGAIN_SEC)
    if not task.cancelled():
        task.exception()


# --- One turn's tree, followed while the turn runs ---


class TurnTree:
    """The tree of one turn's agent process, snapshotted when the turn starts and refreshed while it runs, so a
    stop can end every process the turn ever started, even those whose parent has exited since.

    ``seen`` maps each observed pid to its start time (None if it could not be read). Every refresh checks
    these identities before expanding the tree; a reused pid stays excluded for the rest of the turn."""

    def __init__(self, process: Any, label: str) -> None:
        self.process = process
        self.label = label
        self.seen: dict[int, str | None] = {}
        self._groups: Tree = {}
        self._excluded: set[int] = set()
        self._refreshed = float("-inf")
        self._lock = asyncio.Lock()
        self._ticker: asyncio.Task[None] | None = None
        self._current: Tree = {}
        self._changed = time.monotonic()
        self._wake = asyncio.Event()

    @classmethod
    def track(cls, process: Any, *, label: str) -> TurnTree:
        tree = cls(process, label)
        tree._merge(_tree(process, _snapshot(), {}))
        tree._current = dict(tree._groups)
        tree.seen.update(_start_times(tree.seen) or {})
        return tree

    def _merge(self, tree: Tree) -> list[int]:
        fresh = [pid for pid in tree if pid not in self.seen]
        self._groups.update(tree)
        for pid in fresh:
            self.seen[pid] = None
        return fresh

    async def refresh(self, *, force: bool = False, skip: frozenset[int] = frozenset()) -> None:
        """Merge the current tree into ``seen``; at most once per ``_REFRESH_MIN_SEC`` unless ``force``."""
        async with self._lock:
            if force:
                self.wake()
            if not force and time.monotonic() - self._refreshed < _REFRESH_MIN_SEC:
                return
            table = await asyncio.to_thread(_snapshot)
            if table is None:
                return  # Keep the last observation for cleanup when ps is temporarily unavailable.
            skip = skip | await self._reused(table)
            # A leader's exit does not invalidate an observed member's own identity.
            groups = {pid: pgid for pid, pgid in self._groups.items() if pid in table and pid not in skip}
            observed = _tree(self.process, table, groups, skip=skip)
            unread = [pid for pid in self.seen.keys() | observed.keys()
                      if self.seen.get(pid) is None and pid not in skip]
            starts = (await asyncio.to_thread(_start_times, unread) or {}) if unread else {}
            # A stopped ticker can be cancelled at either lookup. Publish new pids with their identities
            # together, so a cancelled refresh cannot leave them permanently excluded as unknown.
            self._groups = groups
            if observed != self._current:
                self._current = dict(observed)
                self._changed = time.monotonic()
            self._merge(observed)
            for pid in unread:
                if pid in starts:
                    self.seen[pid] = starts[pid]
            self._refreshed = time.monotonic()

    async def checkpoint(self) -> frozenset[int] | None:
        """The resident's processes before one turn; None when their ownership cannot be established."""
        await self.refresh(force=True)
        table = await asyncio.to_thread(_snapshot)
        if table is None:
            return None
        excluded = await self._reused(table)
        current = _tree(self.process, table, self._groups, skip=excluded)
        if self.process.pid not in current or any(self.seen.get(pid) is None for pid in current):
            return None
        if any(pid in table and pid in excluded and pid not in self._excluded for pid in self.seen):
            return None
        return frozenset(self.seen)

    async def end_since(self, checkpoint: frozenset[int] | None) -> bool:
        """End only processes first observed after a turn's checkpoint, preserving the resident and old tools.

        Signal individual, identity-checked pids: signalling a new process group could also reach an old tool
        that joined it. False asks the caller to kill the whole resident when precision cannot be proved.
        """
        if checkpoint is None:
            return False

        async def survivors() -> set[int] | None:
            await self.refresh(force=True)
            table = await asyncio.to_thread(_snapshot)
            if table is None:
                return None
            excluded = await self._reused(table)
            if self.process.pid in excluded or self.process.pid not in table:
                return None
            if _tree(self.process, table, {}).keys() & excluded:
                return None  # a reused identity is in the resident's current tree: precision is lost
            fresh = self.seen.keys() - checkpoint
            if any(pid in table and pid in excluded and pid not in self._excluded for pid in fresh):
                return None  # an observed, detached child is alive but its identity cannot be read
            fresh -= excluded
            alive = {pid for pid in fresh if pid in table}
            if any(self.seen[pid] is None for pid in alive):
                return None
            current = await asyncio.to_thread(_start_times, alive)
            if current is None:
                return None
            return {pid for pid in alive if current.get(pid) == self.seen[pid]}

        signalled: set[int] = set()
        deadline = time.monotonic() + TERM_GRACE_SEC
        while True:
            alive = await survivors()
            if alive is None:
                return False
            if not alive:
                return True
            for pid in alive - signalled:
                _send(os.kill, pid, signal.SIGTERM)
            signalled.update(alive)
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(_POLL_SEC)
        deadline = time.monotonic() + REAP_SEC
        while alive:
            for pid in alive:
                _send(os.kill, pid, signal.SIGKILL)
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(_POLL_SEC)
            alive = await survivors()
            if alive is None:
                return False
        return True

    def wake(self) -> None:
        """Resume fast sampling when a resident starts a new turn."""
        self._changed = time.monotonic()
        self._wake.set()

    def start_ticker(self, interval: float = 0.5) -> None:
        """Poll quickly, then every five seconds after five seconds without a tree change.

        Forced refreshes (including a new turn's checkpoint) wake the ticker and reset its idle age.
        End paths always force a refresh, independent of the periodic discovery interval.
        """
        if self._ticker is None or self._ticker.done():
            self._ticker = asyncio.get_running_loop().create_task(self._tick(interval))

    async def _tick(self, interval: float) -> None:
        while True:
            self._wake.clear()
            try:
                await self.refresh()
            except Exception:
                logger.warning("%s: cannot refresh the process tree", self.label, exc_info=True)
            delay = (max(interval, _TREE_IDLE_INTERVAL_SEC)
                     if time.monotonic() - self._changed >= _TREE_IDLE_SEC else interval)
            try:
                async with asyncio.timeout(delay):
                    await self._wake.wait()
            except asyncio.TimeoutError:
                pass

    async def stop_ticker(self) -> None:
        ticker, self._ticker = self._ticker, None
        await _cancel_ticker(ticker)

    async def _reused(self, table: Table | None = None) -> frozenset[int]:
        """Reject reused identities durably, and unread identities for this observation. Never replace a
        missing initial identity with a later process's start time just because its pid is still present."""
        known = {pid: started for pid, started in self.seen.items() if started is not None}
        current = await asyncio.to_thread(_start_times, known)
        if current is None:
            return frozenset(self.seen) | self._excluded | {self.process.pid}
        self._excluded.update(pid for pid, started in known.items() if pid in current and current[pid] != started)
        missing = self.seen.keys() - current.keys()
        root = self.process.pid
        if root in known and self.process.returncode is not None and root not in current:
            if table is None:
                table = await asyncio.to_thread(_snapshot)
            if table is not None and root not in table:
                # A reaped root still owns its surviving group; an unread live pid does not prove ownership.
                missing.discard(root)
        return frozenset(self._excluded | missing
                         | ({self.process.pid} if self.seen.get(self.process.pid) is None else set()))

    async def begin_end(self) -> None:
        """Refresh and record the tree before the agent is asked to exit on its own: its record (what the next
        start's ``sweep`` ends) stays until ``end`` finishes, though the agent exits first."""
        await self.refresh(force=True)
        if self.process.pid in _recorded:
            _ending.add(self.process.pid)
            await _record_tree(self.process.pid, dict(self._groups))

    async def _strays(self, exclude: frozenset[int]) -> list[_Orphan]:
        """The seen processes the tree no longer reaches (one that left its group, setsid, once its parent exited):
        each still running with the start time the snapshot read, so a reused pid is never among them."""
        reached = _tree(self.process, await asyncio.to_thread(_snapshot), self._groups, skip=exclude)
        known = {pid: started for pid, started in self.seen.items()
                 if started is not None and pid not in reached and pid not in exclude and pid != self.process.pid}
        current = await asyncio.to_thread(_start_times, known) or {}
        return [_Orphan(pid, started) for pid, started in known.items() if current.get(pid) == started]

    async def _end_all(self, exclude: frozenset[int]) -> None:
        """End the tree, and beside it (not delaying its first signal) the seen processes it no longer reaches."""
        async def end_agent() -> None:
            # With no identity, only the live subprocess handle is safe: never infer a group from its pid.
            if (self.process.pid in exclude and self.process.pid not in self._excluded
                    and self.process.returncode is None):
                try:
                    self.process.send_signal(signal.SIGTERM)
                    await asyncio.wait_for(self.process.wait(), TERM_GRACE_SEC)
                except (asyncio.TimeoutError, ProcessLookupError, PermissionError):
                    pass
                finally:
                    if self.process.returncode is None:
                        try:
                            self.process.send_signal(signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass

        async def end_strays() -> None:
            strays = await self._strays(exclude)
            await asyncio.gather(*(_end(stray, label=f"{self.label} (left the tree)", known={}, exclude=exclude)
                                   for stray in strays))

        ending = [asyncio.create_task(coro) for coro in (
            _end(self.process, label=self.label, known=dict(self._groups), exclude=exclude),
            end_strays(), end_agent())]
        try:
            await asyncio.gather(*ending)
        finally:
            # gather propagates cancellation before every child's asynchronous cleanup has finished.
            await asyncio.gather(*ending, return_exceptions=True)

    async def end(self) -> None:
        """End every process of the tree seen so far and of the tree now, then reap the agent."""
        try:
            try:
                await self.stop_ticker()
                await self.refresh(force=True)
                exclude = await self._reused()
            except asyncio.CancelledError:
                # begin_end may already own the exited agent's record. Finish cleanup even when preparation
                # is cancelled, checking identities again before signalling anything from the saved tree.
                await self._end_all(await self._reused())
                raise
            await self._end_all(exclude)
        finally:
            await _reap(self.process, self.label)


def track(process: Any, *, label: str = "agent") -> TurnTree:
    """Snapshot ``process``'s tree now, to follow while its turn runs and to end from."""
    return TurnTree.track(process, label=label)
