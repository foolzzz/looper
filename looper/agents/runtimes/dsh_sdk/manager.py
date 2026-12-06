"""One DSH process per session, a ceiling per resource class, and a startup sweep.

A process started by an earlier run is found from the pid and start time
recorded under the runtime root. The executable name is not consulted.
Stopping a session ends that process tree: SIGTERM, then SIGKILL after three
seconds. Resident and worker sessions have separate ceilings. The cost of one
more process is the largest measured RSS of a running tree, or the heap cap
passed to the process, never a fixed resident size. A full resident class, or
a resident start that does not fit, stops an idle resident in that class
before it reports CAPACITY. A worker start does not stop a resident.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .... import child_env
from ... import proc_tree
from ..dsh_confinement import confined_argv, shell_wire
from ..runner.protocol import ErrorCode, ProtocolError
from .errors import LeaseLost, NodeLaunchRefused, ProcessFailed, SessionExists
from .gateway import SdkGateway
from .hooks import SdkHooks
from .process import (
    ProcessState,
    PromptAnswer,
    ResourceClass,
    SdkProcess,
    ShutdownBudget,
)

if TYPE_CHECKING:
    from ..dsh_sdk_composition import SdkComposition

logger = logging.getLogger(__name__)

# V8 old-space cap placed on the sdk process's own node command line. It is also
# the cost of one new process until a running tree has a measured RSS. It is a cap,
# not a stand-in for the old 250 MB resident-size constant. It is never put in the
# process environment: a shell that process starts would otherwise pass it to every
# node it runs.
MAX_OLD_SPACE_MIB = 256
HEAP_CAP_BYTES = MAX_OLD_SPACE_MIB * 1024 * 1024
# Bytes kept back from the available-memory reading before another process starts.
MEMORY_RESERVE_BYTES = 256 * 1024 * 1024
_MAX_SLOTS = 8
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
_LIVE = frozenset(
    {
        ProcessState.STARTING,
        ProcessState.READY,
        ProcessState.RUNNING,
        ProcessState.STOPPING,
    }
)
# inherited() may carry another runtime's credentials. This process gets a private home instead,
# and those credentials are not part of a DSH session unless the caller passes them in ``env``.
_DROPPED = frozenset(
    {
        "HOME",
        "TMPDIR",
        "TMP",
        "TEMP",
        "DSH_HOME",
        "DSH_AGENTS_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "XDG_RUNTIME_DIR",
        "XDG_CONFIG_DIRS",
        "XDG_DATA_DIRS",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CODEX_API_KEY",
        "CODEX_ACCESS_TOKEN",
        "XAI_API_KEY",
        "GROK_CODE_XAI_API_KEY",
        "GROK_AUTH",
    }
)

_current: SessionManager | None = None


def default_ceiling(
    free_bytes: int | None = None, *, cost_bytes: int | None = None
) -> int:
    """``min(8, free_bytes / cost)``. ``cost`` is measured tree RSS, or the heap cap.

    ``free_bytes`` is memory available to a new process, after the reserve.
    A negative reading counts as none. When free memory cannot be read, the
    ceiling falls open to 8 so a missing reading does not refuse every session.
    """
    cost = HEAP_CAP_BYTES if cost_bytes is None else cost_bytes
    if cost <= 0:
        return 0
    if free_bytes is None:
        try:
            free_bytes = free_memory_bytes()
        except OSError:
            return _MAX_SLOTS
    if free_bytes < 0:
        free_bytes = 0
    return min(_MAX_SLOTS, free_bytes // cost)


def node_heap_option() -> str:
    """The V8 flag placed before the dsh entry on the node command line."""
    return f"--max-old-space-size={MAX_OLD_SPACE_MIB}"


def process_cost(samples: list[int]) -> int:
    """Bytes to budget for one more process.

    The largest measured tree RSS when one exists. Otherwise the heap cap.
    A zero sample is a missing reading, not a free process.
    """
    measured = [item for item in samples if item > 0]
    if not measured:
        return HEAP_CAP_BYTES
    return max(measured)


def free_memory_bytes() -> int:
    """Bytes available for a new sdk process, after ``MEMORY_RESERVE_BYTES``.

    Linux: ``MemAvailable`` from ``/proc/meminfo``. macOS: vm_stat ``Pages free``
    + ``Pages inactive`` + ``Pages speculative``, times ``sysctl hw.pagesize``.
    Not ``vm.page_free_count``. Raises ``OSError`` when that cannot be read.
    """
    return max(0, _gross_available_bytes() - MEMORY_RESERVE_BYTES)


def _gross_available_bytes() -> int:
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        return _linux_available_bytes(meminfo.read_text(encoding="utf-8"))
    page_size = int(
        subprocess.check_output(
            ["sysctl", "-n", "hw.pagesize"], text=True, timeout=2
        ).strip()
    )
    text = subprocess.check_output(["vm_stat"], text=True, timeout=2)
    return _macos_available_bytes(text, page_size)


def _linux_available_bytes(text: str) -> int:
    for line in text.splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    raise OSError("MemAvailable is missing")


def _macos_available_bytes(text: str, page_size: int) -> int:
    """``Pages free`` + ``Pages inactive`` + ``Pages speculative``, times ``page_size``."""
    wanted = ("Pages free", "Pages inactive", "Pages speculative")
    counts: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, raw = line.split(":", 1)
        key = key.strip()
        if key in wanted:
            counts[key] = int(raw.strip().rstrip("."))
    missing = [name for name in wanted if name not in counts]
    if missing:
        raise OSError("vm_stat missing " + ", ".join(missing))
    if page_size <= 0:
        raise OSError("hw.pagesize is not positive")
    return page_size * sum(counts[name] for name in wanted)


def current() -> SessionManager | None:
    """The manager ``enable`` installed in this process, if it is still running."""
    return _current


def enable(
    runtime_root: Path,
    *,
    ceiling: int | None = None,
    ceilings: Mapping[str, int] | None = None,
    executable: str = "dsh",
    worker: bool = False,
) -> SessionManager:
    """Sweep recorded processes, then keep the manager as this process's DSH sdk transport.

    Does not start the Node runner. While it is installed, the ``dsh`` adapter
    refuses every real role, and refuses CLI and runner launches, so a selected
    sdk transport cannot fall through to them.

    With ``worker`` (the experimental switch) the runner's adapter, which the caller enabled first, stays in
    place for every role and only the Worker's runs go through this transport.
    """
    global _current
    manager = SessionManager(
        runtime_root, ceiling=ceiling, ceilings=ceilings, executable=executable
    )
    manager.reap_orphans()
    if worker:
        manager.bind_worker_adapter()
    else:
        manager.bind_adapter()
    _current = manager
    return manager


def session_environment(
    home: Path, extra: Mapping[str, str] | None = None
) -> dict[str, str]:
    """A child's environment: inherited names, minus other runtimes' credentials, plus this session's home.

    ``NODE_OPTIONS`` is removed. The heap cap is on this process's node command
    line, so a shell it starts does not pass the cap to every node it runs.
    """
    base = {
        key: value
        for key, value in child_env.inherited().items()
        if key not in _DROPPED
    }
    merged = {**base, **dict(extra or {}), **_private_paths(home)}
    merged.pop("NODE_OPTIONS", None)
    return merged


def patch_for_launch(launch: Any, cwd: str | Path) -> list[dict[str, Any]]:
    """The patch the CLI path already builds. This layer does not invent a second one."""
    from ..dsh import _launch_patch

    return _launch_patch(launch, cwd)


def sdk_command(executable: str, patch_file: Path, profile: str = "sdk") -> list[str]:
    """``node --max-old-space-size=256 <dsh entry> --profile <profile> --patch <file>``.

    ``profile`` is ``sdk`` except for a launch that loads Agent Profile plugins, which runs in its own fresh profile.

    ``node`` is resolved from the service PATH, the only PATH the sdk composition
    allows. The dsh entry is the real path of ``executable``. A dsh executable
    that is not a Node script is refused. The cap is not put in the environment.
    """
    node, entry = _node_launch(executable)
    return [
        node,
        node_heap_option(),
        entry,
        "--profile",
        profile,
        "--patch",
        str(patch_file),
    ]


def _service_path() -> str:
    """The service PATH. A settings PATH is not consulted, matching the sdk composition."""
    return child_env.inherited().get("PATH") or os.defpath


def _node_launch(executable: str) -> tuple[str, str]:
    path = _service_path()
    node = shutil.which("node", path=path)
    if not node:
        raise NodeLaunchRefused("node is not on the service PATH")
    entry = _resolve_on_path(executable, path)
    if not _is_node_script(entry):
        raise NodeLaunchRefused("the dsh executable is not a Node script")
    return node, str(entry)


def _resolve_on_path(executable: str, path: str) -> Path:
    if os.path.isabs(executable):
        candidate = Path(executable)
    else:
        found = shutil.which(executable, path=path)
        if not found:
            raise NodeLaunchRefused(f"{executable} is not on the service PATH")
        candidate = Path(found)
    try:
        return candidate.resolve(strict=True)
    except OSError as exc:
        raise NodeLaunchRefused("the dsh executable is not a Node script") from exc


def _is_node_script(path: Path) -> bool:
    """True when ``path`` starts with a Node shebang (``node`` or ``env node``)."""
    try:
        with path.open("rb") as handle:
            first = handle.readline(512)
    except OSError:
        return False
    if not first.startswith(b"#!"):
        return False
    tokens = first.decode("utf-8", "replace").strip()[2:].split()
    if not tokens:
        return False
    if Path(tokens[0]).name == "env":
        arguments = [item for item in tokens[1:] if not item.startswith("-")]
        return bool(arguments) and Path(arguments[0]).name == "node"
    return Path(tokens[0]).name == "node"


def _private_paths(home: Path) -> dict[str, str]:
    root = home.parent
    return {
        "HOME": str(home),
        "DSH_HOME": str(root / "dsh"),
        "DSH_AGENTS_HOME": str(root / "agents"),
        "TMPDIR": str(root / "tmp"),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_RUNTIME_DIR": str(home / ".run"),
        "XDG_CONFIG_DIRS": str(home / ".config-dirs"),
        "XDG_DATA_DIRS": str(home / ".data-dirs"),
    }


def _check_session_id(session_id: str) -> str:
    if not isinstance(session_id, str) or _SESSION_ID.fullmatch(session_id) is None:
        raise ProcessFailed(
            "session id must be 1 to 80 letters, digits, dots, underscores or hyphens"
        )
    return session_id


class SessionManager:
    """The sessions this process owns. Startup sweeps records left by a previous one."""

    def __init__(
        self,
        runtime_root: Path,
        *,
        ceiling: int | None = None,
        ceilings: Mapping[str, int] | None = None,
        executable: str = "dsh",
    ) -> None:
        self.runtime_root = Path(runtime_root)
        self.executable = executable
        self.hooks = SdkHooks()
        base = default_ceiling() if ceiling is None else ceiling
        if base < 0:
            raise ValueError("concurrency ceiling must be zero or more")
        self._ceilings = {ResourceClass.RESIDENT: base, ResourceClass.WORKER: base}
        for key, value in dict(ceilings or {}).items():
            kind = ResourceClass(key)
            if value < 0:
                raise ValueError("concurrency ceiling must be zero or more")
            self._ceilings[kind] = value
        self._sessions: dict[str, SdkProcess | _Slot] = {}
        self._lock = threading.Lock()
        self._closed = False
        self._previous_adapter: Any = None
        self._previous_capability: Any = None
        self._previous_entry: Any = None
        self._bound = False
        self._gateway: SdkGateway | None = None
        self.root = self.runtime_root / "dsh-sdk"
        self.session_dir = self.root / "sessions"

    @property
    def gateway(self) -> SdkGateway:
        """The admission gateway of this manager's sessions, listening from its first use."""
        with self._lock:
            if self._closed:
                raise ProcessFailed("the session manager is stopped")
            if self._gateway is None:
                self._gateway = SdkGateway()
            gateway = self._gateway
        gateway.start()
        return gateway

    def turn_open(self, session_id: str) -> bool:
        """Whether Looper has a turn running on the session: the only state in which the gateway admits a request."""
        with self._lock:
            process = self._sessions.get(session_id)
        return isinstance(process, SdkProcess) and process.state is ProcessState.RUNNING

    def session_path(self, session_id: str) -> Path:
        """The private directory of one session: the root a composition for it is built under."""
        return (self.session_dir / _check_session_id(session_id)).absolute()

    @property
    def ceiling(self) -> int:
        """The worker-class ceiling. Resident sessions have their own."""
        return self._ceilings[ResourceClass.WORKER]

    def ceiling_for(self, resource_class: ResourceClass) -> int:
        return self._ceilings[resource_class]

    def reap_orphans(self) -> None:
        """End recorded processes whose pid still has the same start time.

        A record whose pid is dead, or whose pid was reused, is removed and
        that process is left alone. A record whose server is still running is
        left for that server. Nothing is selected by executable name.
        """
        from . import lifecycle

        lifecycle.sweep(self.runtime_root)

    def start(
        self,
        session_id: str,
        *,
        cwd: Path,
        provider: str,
        model: str,
        effort: str | None = None,
        patch: list[dict[str, Any]] | None = None,
        command: Sequence[str] | None = None,
        env: Mapping[str, str] | None = None,
        initialize_timeout: float = 30.0,
        role: str | None = None,
        resource_class: ResourceClass = ResourceClass.WORKER,
        composition: SdkComposition | None = None,
        executable: str | None = None,
        on_note: Callable[[dict[str, Any]], None] | None = None,
        secret: bytes | None = None,
    ) -> SdkProcess:
        """Spawn one process, handshake, and leave it ``ready``.

        A ``role`` is refused until the composition capability flag is set for it. ``resource_class`` selects
        which ceiling the process counts against. A session with no role is the opt-in smoke path.

        With a ``composition`` (built under ``session_path(session_id)``) the process runs exactly that launch:
        its patch file, its allowlisted environment and nothing from ``patch`` or ``env``. After the handshake and
        before the caller can send a prompt, the composition checks the process's stderr for an entry that did not
        activate; on a failure the whole process group is ended and the error is raised. A lost or uncertain
        control-plane lease refuses the start.
        """
        if role is not None:
            from .runtime import RoleRefused, real_role_allowed

            if not real_role_allowed(role):
                raise RoleRefused(role)
        if proc_tree.spawns_fenced():
            raise LeaseLost("the control plane lease is not held; no new sdk session starts")
        if composition is not None:
            if patch is not None or env is not None:
                raise ValueError("a composed launch takes no patch or env of its own")
            if composition.layout.root != (self.session_dir / _check_session_id(session_id)).absolute():
                raise ProcessFailed("the composition was not built for this session's directory")
        if (composition is not None and composition.gateway) != (secret is not None):
            raise ValueError("a gateway launch needs its token channel, and no other launch takes one")
        if not isinstance(resource_class, ResourceClass):
            resource_class = ResourceClass(resource_class)
        session_id = _check_session_id(session_id)
        if self._closed:
            raise ProcessFailed("the session manager is stopped")
        cwd = Path(cwd)
        home = self.session_dir / session_id / "home"
        self._reserve(session_id, resource_class)
        directory = self.session_dir / session_id
        try:
            _private_tree(directory)
            for name in ("home", "dsh", "agents", "tmp"):
                _private_tree(directory / name)
            if composition is not None:
                # The composition wrote its patch before anything started and fixed its environment.
                patch_path = composition.patch_file
                child_env_map = dict(composition.env)
                profile = composition.profile
            else:
                profile = "sdk"
                rows = self.hooks.plugins.apply(list(patch or []))
                rows = self.hooks.platform_tools.apply(rows)
                rows = self.hooks.read_only.apply(rows)
                patch_path = directory / "patch.json"
                _write_private(patch_path, json.dumps(rows, separators=(",", ":")))
                child_env_map = session_environment(home, env)
            argv = (
                list(command)
                if command is not None
                else sdk_command(executable or self.executable, patch_path, profile)
            )
            wire = shell_wire(
                cwd=str(cwd), home=str(home), runtime_root=str(self.runtime_root), role=role)
            argv = confined_argv(argv, wire)
            process = SdkProcess(
                session_id=session_id,
                argv=argv,
                cwd=cwd,
                env=child_env_map,
                stderr_path=directory / "stderr.log",
                runtime_root=self.runtime_root,
                resource_class=resource_class,
                secret=secret,
            )
        except Exception:
            self._drop(session_id)
            raise
        self._remember(session_id, process)
        process.on_note = on_note
        if proc_tree.spawns_fenced():
            # The lease was lost after the check above and before this process was recorded: the fence's sweep
            # ended only what it saw, so this one is ended here and no prompt can reach it.
            exc = LeaseLost("the control plane lease is not held; no new sdk session starts")
            process.fail(exc)
            try:
                process.close()
            except Exception:
                logger.info("dsh sdk session %s did not close after a lost lease", session_id)
            self._drop(session_id)
            raise exc
        params: dict[str, Any] = {"cwd": str(cwd), "provider": provider, "model": model}
        if effort:
            params["reasoningEffort"] = effort
        try:
            process.initialize(params, timeout=initialize_timeout)
            if composition is not None:
                # DSH keeps serving when an optional entry (the guard, the shell) fails to activate, so this is
                # the host's own check, before any prompt. An error here ends the process group too.
                composition.require_active(stderr=process.stderr_text())
        except Exception as exc:
            if composition is not None:
                process.fail(exc)  # the whole process group, at once: nothing is waiting for a goodbye
            try:
                process.close()
            except Exception:
                logger.info(
                    "dsh sdk session %s did not close after a failed handshake",
                    session_id,
                )
            raise
        return process

    def prompt(
        self, session_id: str, text: str, *, timeout: float = 30.0
    ) -> PromptAnswer:
        """One plain prompt. A second prompt while the turn is running is refused, not steered.

        The turn is claimed under the pool lock before the request is sent, the
        same lock that selects an idle resident. A resident in a turn is not idle.
        """
        session_id = _check_session_id(session_id)
        self.hooks.admission.before_prompt(session_id, text)
        with self._lock:
            process = self._sessions.get(session_id)
            if not isinstance(process, SdkProcess):
                raise ProcessFailed(f"no sdk session {session_id}")
            process.claim_turn()
        return process.prompt(text, timeout=timeout, claimed=True)

    def set_waiting(self, session_id: str, waiting: bool) -> None:
        """A resident waiting on other work is not idle and is not reclaimed."""
        self.get(session_id).set_waiting(waiting)

    def cancel(self, session_id: str) -> None:
        """No cancel behaviour in this layer."""
        self.hooks.cancel.cancel(session_id)

    def shutdown(self, session_id: str, budget: ShutdownBudget | None = None) -> None:
        process = self.get(session_id)
        process.shutdown(budget)
        self._drop(session_id)

    def get(self, session_id: str) -> SdkProcess:
        with self._lock:
            process = self._sessions.get(session_id)
        if not isinstance(process, SdkProcess):
            raise ProcessFailed(f"no sdk session {session_id}")
        return process

    def bind_adapter(self) -> None:
        """Refuse CLI and runner launches on the ``dsh`` adapter until ``stop``."""
        if self._bound:
            return
        from .runtime import install

        self._previous_adapter = install()
        self._bound = True

    def bind_worker_adapter(self) -> None:
        """Route the Worker's runs through this transport; every other role keeps the runner adapter."""
        if self._bound:
            return
        from .worker import install_worker

        self._previous_adapter, self._previous_capability, self._previous_entry = install_worker(self)
        self._bound = True

    async def stop(self) -> None:
        """Shut every live session down and restore the previous ``dsh`` adapter."""
        await asyncio.to_thread(self.close)

    def close(self) -> None:
        global _current
        with self._lock:
            if self._closed:
                return
            self._closed = True
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for process in sessions:
            try:
                process.close()
            except Exception:
                logger.info("dsh sdk session %s did not close", process.session_id)
        if self._gateway is not None:
            self._gateway.close()
            self._gateway = None
        if self._bound:
            from .runtime import restore, set_capability

            restore(self._previous_adapter)
            from . import steer

            steer.disable()
            if self._previous_capability is not None:
                set_capability(self._previous_capability)
            if self._previous_entry is not None:
                from ..dsh_sdk_launch import restore_entry

                restore_entry(self._previous_entry)
                self._previous_entry = None
            self._bound = False
        if _current is self:
            _current = None

    def _reserve(self, session_id: str, resource_class: ResourceClass) -> None:
        """Hold a slot before spawn.

        An idle resident is stopped when the resident class is full, or when a
        new resident does not fit in available memory. A worker does not stop a
        resident. What is still full raises CAPACITY.
        """
        victims: list[SdkProcess] = []
        retiring: SdkProcess | None = None
        try:
            while True:
                fits = self._memory_fits()
                with self._lock:
                    existing = self._sessions.get(session_id)
                    if existing is not None and existing.state in _LIVE:
                        raise SessionExists(
                            f"session {session_id} already has a process"
                        )
                    slot_free = (
                        self._live_count(resource_class)
                        < self._ceilings[resource_class]
                    )
                    if slot_free and fits:
                        if isinstance(existing, SdkProcess):
                            retiring = existing
                        self._sessions[session_id] = _Slot(resource_class)
                        return
                    victim = self._oldest_idle(resource_class)
                    if victim is None:
                        if slot_free:
                            raise self._memory_capacity()
                        raise self._capacity(resource_class)
                    # This lock is the one ``prompt`` holds while it claims the turn,
                    # so the ready check and the claim cannot interleave.
                    self._sessions.pop(victim.session_id, None)
                victims.append(victim)
                _stop_quiet(victim)
        finally:
            for victim in victims:
                _stop_quiet(victim)
            if retiring is not None:
                retiring.close()

    def _memory_fits(self) -> bool:
        """True when one more process of the measured cost fits.

        Available memory already excludes the RSS of running processes. The
        samples only estimate the next process. They are not added again.
        An unreadable memory reading does not refuse the start.
        """
        try:
            usable = free_memory_bytes()
        except OSError:
            return True
        cost = process_cost(self._rss_samples())
        if cost <= 0:
            return True
        return cost <= usable

    def _rss_samples(self) -> list[int]:
        with self._lock:
            processes = [
                item
                for item in self._sessions.values()
                if isinstance(item, SdkProcess)
                and item.state in _LIVE
                and item.proc.poll() is None
            ]
        return [proc_tree.tree_rss_bytes(process.pid) for process in processes]

    def _live_count(self, resource_class: ResourceClass) -> int:
        return sum(
            1
            for item in self._sessions.values()
            if item.state in _LIVE and item.resource_class is resource_class
        )

    def _oldest_idle(self, resource_class: ResourceClass) -> SdkProcess | None:
        """The oldest ready resident in this class that is not waiting. A turn in progress is not idle."""
        if resource_class is not ResourceClass.RESIDENT:
            return None
        idle = [
            item
            for item in self._sessions.values()
            if isinstance(item, SdkProcess)
            and item.resource_class is ResourceClass.RESIDENT
            and item.state is ProcessState.READY
            and not item.waiting
        ]
        if not idle:
            return None
        return min(idle, key=lambda item: item.born)

    def _memory_capacity(self) -> ProtocolError:
        return ProtocolError(
            ErrorCode.CAPACITY,
            "CAPACITY: sdk process does not fit in available memory",
        )

    def _capacity(self, resource_class: ResourceClass) -> ProtocolError:
        limit = self._ceilings[resource_class]
        return ProtocolError(
            ErrorCode.CAPACITY,
            f"CAPACITY: sdk {resource_class.value} pool has {limit} session slots; all are in use",
        )

    def _remember(self, session_id: str, process: SdkProcess) -> None:
        with self._lock:
            self._sessions[session_id] = process

    def _drop(self, session_id: str) -> None:
        with self._lock:
            current_process = self._sessions.get(session_id)
            if (
                isinstance(current_process, SdkProcess)
                and current_process.state in _LIVE
            ):
                return
            self._sessions.pop(session_id, None)


class _Slot:
    """A reserved ceiling slot that is not a process yet. Its state stays ``starting``."""

    state = ProcessState.STARTING
    session_id = ""
    waiting = False
    born = 0.0

    def __init__(self, resource_class: ResourceClass) -> None:
        self.resource_class = resource_class

    def close(self) -> None:
        return None


def _stop_quiet(process: SdkProcess) -> None:
    try:
        process.shutdown(ShutdownBudget(response_s=2.0, eof_s=1.0))
    except Exception:
        logger.info(
            "dsh sdk session %s did not stop while freeing a slot", process.session_id
        )
        try:
            process.close()
        except Exception:
            logger.info(
                "dsh sdk session %s did not close while freeing a slot",
                process.session_id,
            )


def _private_tree(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)


def _write_private(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
