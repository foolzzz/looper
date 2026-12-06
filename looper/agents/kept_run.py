"""A runtime run whose process and byte streams are held by a keeper."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import BinaryIO

import looper
from . import file_io, keeper, output_gate, proc_tree, thread_spawn, worker_confinement
from .agent_settings import AgentType
from .keeper.client import KeeperClient, KeeperGone
from .keeper.protocol import ErrorCode, KeeperError, MAX_STDIN_BYTES, Stream
from .process_confinement import ConfinementError, ConfinementReason
from .runtimes.channel import RunStartError, RunStartTimeout

logger = logging.getLogger(__name__)

# How long a kept run waits for its keeper to open the control socket.
KEEPER_START_TIMEOUT_S = 30
_KEEPER_LOG_TAIL_BYTES = 4096


def _keeper_log_tail(path: Path) -> str:
    try:
        with path.open("rb") as source:
            source.seek(0, os.SEEK_END)
            size = source.tell()
            source.seek(max(0, size - _KEEPER_LOG_TAIL_BYTES))
            return source.read().decode("utf-8", errors="replace")
    except OSError as exc:
        return f"<unreadable: {exc}>"


def _write_child_environment(directory: Path, environment: dict[str, str]) -> BinaryIO:
    source = tempfile.TemporaryFile(dir=directory)
    try:
        source.write(json.dumps(environment).encode("utf-8"))
        source.seek(0)
        return source
    except BaseException:
        source.close()
        raise


async def _child_environment_source(directory: Path, environment: dict[str, str]) -> BinaryIO:
    creating = asyncio.create_task(file_io.run(_write_child_environment, directory, environment))
    try:
        return await asyncio.shield(creating)
    except asyncio.CancelledError:
        # Finish the file operation before launch cleanup can remove its directory.
        while not creating.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait((creating,))
        if not creating.cancelled() and creating.exception() is None:
            creating.result().close()
        raise


class KeptRunState(StrEnum):
    STARTING = "starting"
    ATTACHED = "attached"
    DETACHED = "detached"
    ENDED = "ended"
    LOST = "lost"
    FENCED = "fenced"


class DetachKind(StrEnum):
    DETACHED = "detached"
    BUSY = "busy"
    FINISHING = "finishing"
    NOT_ATTACHED = "not_attached"
    LOST = "lost"
    # A guarded detach found that its controller no longer holds the keeper, or a detach record already exists.
    SUPERSEDED = "superseded"


def _create_json(path: Path, data: dict) -> None:
    """``keeper.write_json`` that never replaces a file: FileExistsError when ``path`` exists (the link is atomic)."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.new")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        keeper._write_all(fd, json.dumps(data, ensure_ascii=True).encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.link(temporary, path)
    finally:
        os.unlink(temporary)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class DetachOutcome:
    kind: DetachKind
    consumed: int | None = None


@dataclass(frozen=True)
class RunHold:
    task_id: str
    step_id: str
    role: AgentType


class AdoptOutcome(StrEnum):
    ADOPTED = "adopted"
    END_PENDING = "end_pending"
    FAILED = "failed"
    NOT_CANDIDATE = "not_candidate"


class AdoptFailure(StrEnum):
    FILES = "files"
    LOG_SHORT = "log_short"
    HOLD_MISMATCH = "hold_mismatch"
    LAUNCH_CHANGED = "launch_changed"
    RECORD_NOT_RUNNING = "record_not_running"
    KEEPER_UNREACHABLE = "keeper_unreachable"
    PROTOCOL = "protocol"


@dataclass(frozen=True)
class AdoptResult:
    outcome: AdoptOutcome
    failure: AdoptFailure | None = None
    detail: str = ""


class AttachError(Exception):
    def __init__(self, failure: AdoptFailure, detail: str = ""):
        self.failure = failure
        super().__init__(detail or failure.value)


@dataclass(frozen=True)
class KeeperSettings:
    epoch: int


class KeeperLost(Exception):
    """The run lost its supervisor before its exit could be observed."""


class KeptStream:
    """Expose contiguous complete lines, keeping the parser's delivery offset."""

    def __init__(self):
        self.offset = self.delivered = 0
        self.idle = asyncio.Event()
        self._ready = asyncio.Event()
        self._pending, self._readable = bytearray(), bytearray()
        self._paused = self._eof = False
        self.eof_delivered = False
        self.replay_until: int | None = None
        self.replay_finished = asyncio.Event()
        # Bytes the consumer read but has not handed on while it waits at the closed output gate (``wait_at_gate``).
        self.held = 0
        self.handed_off = False

    async def wait_at_gate(self, held: int) -> None:
        """The consumer's wait while run output is not consumed (``output_gate``), ``held`` being what it read and has
        not handed on yet. Waiting there, it has processed everything before ``delivered - held`` (what it has not
        read yet was never delivered), as when it waits in ``read``: ``idle`` says so, and a detach may record that
        offset. Once the stream was handed to the next controller the consumer never goes on (its task is
        cancelled)."""
        if output_gate.paused():
            self.held = held
            self.idle.set()
            await output_gate.wait_open()
            self.held = 0
            self.idle.clear()  # it goes on: what it hands on or reads next is not processed yet
        if self.handed_off:
            await asyncio.Future()

    def feed(self, offset, data):
        if offset != self.offset or self._eof:
            raise ValueError("noncontiguous keeper stdout")
        self.offset += len(data)
        self._pending.extend(data)
        self._publish()

    def feed_eof(self, offset):
        if offset != self.offset:
            raise ValueError("noncontiguous keeper stdout EOF")
        self._eof = True
        self._publish()

    def _publish(self):
        if not self._paused:
            end = len(self._pending) if self._eof else self._pending.rfind(b"\n") + 1
            if self.replay_until is not None and not self.replay_finished.is_set():
                end = min(end, self.replay_until - self.delivered - len(self._readable))
            self._readable.extend(self._pending[:end])
            del self._pending[:end]
            if self._readable or self._eof:
                self.idle.clear()
                self._ready.set()

    def pause(self):
        self._paused = True

    def resume(self):
        self._paused = False
        self._publish()

    async def read(self, n=-1) -> bytes:
        if n == 0:
            return b""
        self.held = 0
        while not self._readable:
            if (self.replay_until is not None and not self.replay_finished.is_set()
                    and self.delivered == self.replay_until):
                # read() is called again only once the parser has yielded every buffered event.
                self.idle.set()
                self.replay_finished.set()
                await asyncio.sleep(0)
                self._publish()
                if self._readable:
                    break
            if self._eof and not self._paused:
                self.eof_delivered = True
                return b""
            self._ready.clear()
            self.idle.set()
            await self._ready.wait()
        end = len(self._readable) if n < 0 else min(n, len(self._readable))
        data = bytes(self._readable[:end])
        del self._readable[:end]
        self.delivered += len(data)
        return data


class KeptStdin:
    def __init__(self, client, active: Callable[[], bool], on_stale: Callable[[], None]):
        self._client, self._active, self._on_stale = client, active, on_stale
        self.offset = 0
        self.inflight: asyncio.Future | None = None
        self._buffer = bytearray()
        self._lock = asyncio.Lock()
        self._closing = False
        self._close_task: asyncio.Task | None = None

    def write(self, data):
        if not self._active() or self._closing:
            raise BrokenPipeError("keeper stdin is closed")
        self._buffer.extend(data)

    async def drain(self):
        if self.inflight is None:
            self.inflight = asyncio.create_task(self._drain())
            # A channel's send timeout does not retract a queued write. Keep its ACK and
            # offset update alive even if the sender stops waiting.
            self.inflight.add_done_callback(lambda task: None if task.cancelled() else task.exception())
        await asyncio.shield(self.inflight)

    async def _drain(self):
        async with self._lock:
            try:
                while self._buffer and self._active():
                    piece = bytes(self._buffer[:MAX_STDIN_BYTES])
                    self.offset = await self._client.stdin_write(piece, expect_offset=self.offset)
                    del self._buffer[:len(piece)]
            except KeeperError as exc:
                if exc.code == ErrorCode.OFFSET_MISMATCH:
                    raise RuntimeError("keeper stdin offset mismatch") from exc
                if exc.code == ErrorCode.CHILD_EXITED:
                    raise BrokenPipeError("keeper child exited") from exc
                if exc.code == ErrorCode.STALE_CONTROLLER:
                    self._on_stale()
                    raise ConnectionResetError("keeper controller replaced") from exc
                raise
            except KeeperGone as exc:
                raise ConnectionResetError(str(exc)) from exc
            finally:
                self.inflight = None

    def close(self):
        if not self._closing:
            self._closing = True
            if self._active():
                self._close_task = asyncio.create_task(self._close())

    async def _close(self):
        async with self._lock:
            if self._active():
                try:
                    await self._client.stdin_close()
                except (KeeperGone, KeeperError, TimeoutError):
                    pass  # output and child/exited still decide the run's outcome

    def is_closing(self):
        return self._closing


class KeptProcess:
    stderr = None

    def __init__(self, run):
        self.pid = None
        self.returncode = None
        self.stdout = KeptStream()
        self.stdin = KeptStdin(run._client, run._active, run._stale)
        self._run = run

    async def wait(self) -> int:
        return await self._run.wait()


class KeptRun:
    def __init__(self, runtime, command, *, launch, cwd, session_dir, label, run_dir,
                 runtime_root, epoch, on_stale: Callable[[str], None], grant: dict | None = None,
                 prompt_file: Path | None = None, project_id: str | None = None,
                 confinement_host: worker_confinement.Host | None = None):
        from looper import components

        self._runtime, self._command, self._launch = runtime, command, launch
        self._cwd, self._session_dir, self._label = cwd, session_dir, label
        self._prompt_file, self._project_id = prompt_file, project_id
        self._confinement_host = confinement_host
        self.run_dir, self._runtime_root = Path(run_dir), Path(runtime_root)
        self._epoch, self._on_stale = epoch, on_stale
        self._grant = grant
        self.state = KeptRunState.STARTING
        # False once a write of what this run's output produced failed and was dropped: the delivered offset then
        # runs ahead of what is stored, so ``detach`` must not record it.
        self.clean = True
        self._client = KeeperClient()
        self._client.hold = output_gate.wait_open
        self._process = KeptProcess(self)
        self._keeper_process = self._channel = None
        self._finished = asyncio.Event()
        self._ending = False
        self._owns_dir = False
        self._file_mode = False
        self._client.on_data = self._data
        self._client.on_eof = self._eof
        self._client.on_exited = self._exited
        self._client.on_replaced = lambda epoch: self._stale()
        self._client.on_closing = self._closing
        self._client.on_closed = self._closed
        self.manifest = {"manifest_version": 1, "run_id": self.run_dir.name, "record_id": None,
                         "runtime_type": runtime.type, "command": command, "work_dir": str(cwd),
                         "orphan_timeout_s": keeper.DEFAULT_ORPHAN_TIMEOUT_S,
                         "stdout_limit_bytes": keeper.DEFAULT_STDOUT_LIMIT_BYTES,
                         "adoption": components.loaded_manifest().adoption}

    @property
    def command(self):
        return self._command

    @property
    def launch_record(self):
        if record := self.manifest.get("process_confinement"):
            return {"process_confinement": record}
        return {}

    @property
    def pid(self):
        return self._process.pid

    @property
    def channel(self):
        assert self._channel is not None
        return self._channel

    def set_record(self, record_id):
        self.manifest["record_id"] = record_id

    @property
    def replay_until(self):
        return self._process.stdout.replay_until

    @property
    def replay_finished(self):
        return self._process.stdout.replay_finished

    @property
    def replaying(self):
        return self.replay_until is not None and not self.replay_finished.is_set()

    @classmethod
    async def attach(cls, run_dir, *, runtime, launch, epoch, on_stale, label):
        run_dir = Path(run_dir)
        manifest = await keeper.read_json_off_loop(run_dir / keeper.MANIFEST)
        state = await keeper.read_json_off_loop(run_dir / keeper.STATE)
        detach = await keeper.read_json_off_loop(run_dir / keeper.DETACH)
        try:
            if manifest is None or state is None or detach is None:
                raise ValueError("missing or invalid keeper files")
            if (manifest.get("manifest_version") != 1 or state.get("format") != keeper.STATE_FORMAT
                    or detach.get("format") != 1):
                raise ValueError("invalid keeper file format")
            replay_until = detach["consumed"]["stdout"]
            if type(replay_until) is not int or replay_until < 0:
                raise ValueError("invalid consumed stdout offset")
            command, cwd = manifest["command"], Path(manifest["work_dir"])
            if (not isinstance(command, list) or not command
                    or any(not isinstance(arg, str) for arg in command)):
                raise ValueError("invalid keeper command")
            child_state = keeper.KeeperState(state["state"])
            if child_state == keeper.KeeperState.EXITED:
                for name in ("exit_code", "signal"):
                    if state[name] is not None and type(state[name]) is not int:
                        raise ValueError(f"invalid keeper {name}")
            size = (run_dir / keeper.STDOUT).stat().st_size
            if replay_until > size:
                raise AttachError(AdoptFailure.LOG_SHORT, "stdout log ends before its consumed offset")
            if replay_until:
                with (run_dir / keeper.STDOUT).open("rb") as source:
                    source.seek(replay_until - 1)
                    if source.read(1) != b"\n":
                        raise ValueError("consumed stdout offset is not an event boundary")
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise AttachError(AdoptFailure.FILES, str(exc)) from exc
        runtime_root = run_dir.parents[2]
        session_dir = None
        if manifest.get("room_seat"):
            from .room import run_session_dir
            session_dir = run_session_dir(runtime_root, runtime.type, manifest["task_id"], manifest["run_id"])
        run = cls(runtime, command, launch=launch, cwd=cwd, session_dir=session_dir, label=label,
                  run_dir=run_dir, runtime_root=runtime_root, epoch=epoch, on_stale=on_stale)
        run.manifest = manifest
        stream = run._process.stdout
        stream.replay_until = replay_until
        if replay_until == 0:
            stream.replay_finished.set()
        try:
            if child_state != keeper.KeeperState.EXITED:
                try:
                    await run._client.connect(run_dir / keeper.SOCKET)
                except (ConnectionError, OSError):
                    # The keeper can finish normally between the state read and connect.
                    latest = await keeper.read_json_off_loop(run_dir / keeper.STATE)
                    if not latest or latest.get("state") != keeper.KeeperState.EXITED:
                        raise
                    state, child_state = latest, keeper.KeeperState.EXITED
            if child_state == keeper.KeeperState.EXITED:
                if state.get("stdout_truncated"):
                    raise AttachError(AdoptFailure.LOG_SHORT, "stdout log truncated; replay unavailable")
                if state.get("format") != keeper.STATE_FORMAT or any(
                        name not in state or (state[name] is not None and type(state[name]) is not int)
                        for name in ("exit_code", "signal")):
                    raise AttachError(AdoptFailure.FILES, "invalid exited keeper state")
                run._file_mode = True
                run.state = KeptRunState.ATTACHED
                run._process.stdin._closing = True
                run._process.stdin.offset = detach.get("stdin_offset", 0)
                with (run_dir / keeper.STDOUT).open("rb") as source:
                    while data := source.read(keeper.CHUNK):
                        stream.feed(stream.offset, data)
                        await asyncio.sleep(0)
                stream.feed_eof(stream.offset)
                run._exited(state["exit_code"], state["signal"])
            else:
                result = await run._client.initialize(epoch=epoch, looper_version=looper.__version__)
                run._process.pid = result["child"]["pid"]
                run._process.stdin.offset = result["offsets"]["stdin"]
                run._process.stdin._closing = result["stdin_closed"]
                if result["child"]["state"] == keeper.KeeperState.EXITED:
                    run._exited(result["child"]["exit_code"], result["child"]["signal"])
                await run._client.subscribe(Stream.STDOUT, 0)
                if not run._active():
                    raise KeeperGone("keeper connection ended during attachment")
                run.state = KeptRunState.ATTACHED
            run._channel = runtime.run_channel(run._process, launch=launch, cwd=cwd, session_dir=session_dir)
            (run_dir / keeper.DETACH).unlink()
            run._owns_dir = True
            return run
        except BaseException as exc:
            if isinstance(exc, KeeperError) and exc.code == ErrorCode.STALE_CONTROLLER:
                run._stale()
            # Adoption's caller owns interruption and process cleanup on failure.
            await run._client.close()
            await run._client.wait_closed()
            raise

    def _active(self):
        return self.state in (KeptRunState.STARTING, KeptRunState.ATTACHED)

    async def _start_timeout_evidence(self) -> str:
        tail = await asyncio.to_thread(_keeper_log_tail, self.run_dir / keeper.LOG)
        state = await keeper.read_json_off_loop(self.run_dir / keeper.STATE)
        return f"state={state!r} keeper.log={' '.join(tail.split())!r}"

    def _stale(self):
        if self._active():
            self.fence()
            self._on_stale("a keeper reported a newer control plane")

    def _check_launch(self):
        if proc_tree.spawns_fenced() or self.state is KeptRunState.FENCED:
            self.fence()
            raise RunStartError("keeper launch refused: control plane is fenced")
        if not self._active():
            raise RunStartError("keeper connection ended during startup")

    async def launch(self):
        self._check_launch()
        created = False
        try:
            confined = await worker_confinement.prepare(
                self.command, host=self._confinement_host, runtime_root=self._runtime_root, project_id=self._project_id,
                cwd=self._cwd, launch=self._launch, env=self._launch.environment(),
                prompt_file=self._prompt_file, session_dir=self._session_dir)
            self._check_launch()
            if confined.record:
                self.manifest["process_confinement"] = confined.record
            self.run_dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.run_dir.mkdir(mode=0o700)
            created = True
            self._owns_dir = True
            keeper.write_json(self.run_dir / keeper.MANIFEST, self.manifest)
            if self._grant is not None:
                keeper.write_json(self.run_dir / keeper.GRANT, self._grant)
            fd = os.open(self.run_dir / keeper.LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                spawned = asyncio.get_running_loop().time()
                with contextlib.ExitStack() as stack:
                    environment = confined.environment
                    boot_options = {}
                    inherited_fds = {}
                    if confined.record and confined.record["mode"] == "enforced":
                        # The keeper runs on the host. Hand the runtime environment to its child
                        # separately so the runtime's variables never configure the keeper itself.
                        source = stack.enter_context(await _child_environment_source(self.run_dir, environment))
                        self._check_launch()
                        descriptor = source.fileno()
                        boot_options["child_env_fd"] = descriptor
                        inherited_fds["pass_fds"] = (descriptor,)
                        environment = {"PATH": os.defpath}
                    self._keeper_process = await thread_spawn.start(
                        *keeper.boot_argv(sys.executable, Path(looper.__file__).resolve().parent.parent,
                                          self.run_dir, self._runtime_root, str(self._cwd), confined.argv,
                                          **boot_options),
                        env=environment, stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.DEVNULL, stderr=fd, cwd=self.run_dir, start_new_session=True,
                        **inherited_fds)
            finally:
                os.close(fd)
            deadline = spawned + KEEPER_START_TIMEOUT_S
            while True:
                self._check_launch()
                if self._keeper_process.returncode is not None:
                    code = self._keeper_process.returncode
                    state = await keeper.read_json_off_loop(self.run_dir / keeper.STATE) or {}
                    detail = state.get("error") or "keeper exited before connecting"
                    raise RunStartError(f"{detail} (exit status {code})")
                try:
                    await self._client.connect(self.run_dir / keeper.SOCKET, timeout=0.1)
                    break
                except OSError:
                    if asyncio.get_running_loop().time() >= deadline:
                        evidence = await self._start_timeout_evidence()
                        logger.error("keeper did not open its control socket for %s within %s s; %s",
                                     self._label, KEEPER_START_TIMEOUT_S, evidence)
                        raise RunStartTimeout(
                            "keeper did not open its control socket within "
                            f"{KEEPER_START_TIMEOUT_S} s for {self._label}; {evidence}") from None
                    await asyncio.sleep(0.05)
            socket_ms = int((asyncio.get_running_loop().time() - spawned) * 1000)
            self._check_launch()
            result = await self._client.initialize(epoch=self._epoch, looper_version=looper.__version__)
            self._check_launch()
            self._process.pid = result["child"]["pid"]
            self._process.stdin.offset = result["offsets"]["stdin"]
            if result["child"]["state"] == keeper.KeeperState.EXITED:
                self._exited(result["child"]["exit_code"], result["child"]["signal"])
            await self._client.subscribe(Stream.STDOUT, 0)
            if not self._active():
                raise RunStartError("keeper connection ended during startup")
            self.state = KeptRunState.ATTACHED
            self._channel = self._runtime.run_channel(self._process, launch=self._launch, cwd=self._cwd,
                                                      session_dir=self._session_dir)
            logger.info("keeper control socket open for %s (run %s) in %d ms",
                        self._label, self.run_dir.name, socket_ms)
        except BaseException as exc:
            if isinstance(exc, KeeperError) and exc.code == ErrorCode.STALE_CONTROLLER:
                self._stale()
            await self.end()
            message = str(exc)
            try:
                if created and isinstance(exc, KeeperGone):
                    # A failed spawn can close an already connected socket before initialize replies.
                    state = await keeper.read_json_off_loop(self.run_dir / keeper.STATE) or {}
                    message = state.get("error") or message
            finally:
                # Cancellation of that read must not skip removing the directory.
                if created:
                    await asyncio.to_thread(self.release)
            if (isinstance(exc, (OSError, KeeperError, KeeperGone, TimeoutError, RunStartError))
                    and not isinstance(exc, ConfinementError)
                    and self.manifest.get("process_confinement", {}).get("mode") == "enforced"):
                raise ConfinementError(ConfinementReason.SANDBOX_UNAVAILABLE, message) from exc
            if isinstance(exc, (OSError, KeeperError, KeeperGone, TimeoutError)):
                raise RunStartError(message) from exc
            raise

    def _data(self, stream, offset, data):
        if self._active() and stream == Stream.STDOUT:
            self._process.stdout.feed(offset, data)

    def _eof(self, stream, offset):
        if self._active() and stream == Stream.STDOUT:
            self._process.stdout.feed_eof(offset)

    def _exited(self, exit_code, sig):
        if self._active():
            self._process.returncode = exit_code if exit_code is not None else -sig if sig else 0
            self._finished.set()

    def _closing(self, stdout_offset, stderr_offset):
        if self._active():
            self._finish_output(stdout_offset)

    def _finish_output(self, offset):
        stream = self._process.stdout
        if stream.offset < offset:
            with (self.run_dir / keeper.STDOUT).open("rb") as source:
                source.seek(stream.offset)
                while stream.offset < offset:
                    data = source.read(min(keeper.CHUNK, offset - stream.offset))
                    if not data:
                        raise KeeperLost("keeper stdout log is incomplete")
                    stream.feed(stream.offset, data)
        stream.feed_eof(stream.offset)

    async def _take_exit(self, *, ending: bool = False) -> bool:
        """Settle an exit reported by child/exited or recorded by the keeper.

        A lost connection says nothing about the child. Output that was not
        delivered is read from the log. The state file is read off the loop.
        A run that is no longer active, whose ending flag changed during that
        read, or that already has an exit, is left as it is.
        """
        if self._process.returncode is None:
            state = await keeper.read_json_off_loop(self.run_dir / keeper.STATE) or {}
            if not self._active() or self._ending != ending:
                return False
            if self._process.returncode is None:
                exit_code, sig = state.get("exit_code"), state.get("signal")
                if (state.get("state") != keeper.KeeperState.EXITED
                        or (type(exit_code) is not int and type(sig) is not int)):
                    return False
                logger.warning("keeper connection lost before an exit arrived for %s; using the keeper's record",
                               self._label)
                self._exited(exit_code, sig)
        self._finish_output((self.run_dir / keeper.STDOUT).stat().st_size)
        return True

    async def _closed(self):
        if not self._active() or self._ending:
            return
        if await self._take_exit():
            return
        if not self._active() or self._ending or self._process.returncode is not None:
            return
        self.state = KeptRunState.LOST
        self._process.stdout.feed_eof(self._process.stdout.offset)
        try:
            await self._end_orphan()
        finally:
            self._finished.set()

    def _orphan_fenced(self) -> bool:
        return self.state in (KeptRunState.FENCED, KeptRunState.DETACHED) or proc_tree.spawns_fenced()

    async def _end_orphan(self):
        if self._orphan_fenced():
            return
        state = await keeper.read_json_off_loop(self.run_dir / keeper.STATE) or {}
        if self._orphan_fenced():
            return
        if state.get("child_pid") and state.get("child_started"):
            await proc_tree.end_orphan(state["child_pid"], state["child_started"], label=self._label)
            if self._orphan_fenced():
                return
            path = self._runtime_root / proc_tree.RECORDS_DIR / f"{state['child_pid']}.json"
            record = await keeper.read_json_off_loop(path) or {}
            if self._orphan_fenced():
                return
            if record.get("started") == state["child_started"]:
                path.unlink(missing_ok=True)

    def mark_dirty(self) -> None:
        self.clean = False

    def _still_ours(self, epoch: int) -> bool:
        """For a guarded detach: the keeper's state file still names ``epoch`` as its controller."""
        state = keeper.read_json(self.run_dir / keeper.STATE) or {}
        return type(state.get("controller_epoch")) is int and state["controller_epoch"] == epoch

    async def detach(self, *, epoch: int, timeout: float, guarded: bool = False) -> DetachOutcome:
        """Record where the next controller resumes consuming (``detach.json``) and let go of the run.

        ``guarded`` (a control plane that is giving up its lock without a planned stop): the record is written only
        while the keeper's state file still names ``epoch`` as its controller, and never over an existing record, so
        nothing written late by a replaced control plane can be believed by its successor."""
        if self.state is not KeptRunState.ATTACHED:
            return DetachOutcome(DetachKind.LOST if self.state is KeptRunState.LOST else DetachKind.NOT_ATTACHED)
        if self._ending or not self.clean:
            return DetachOutcome(DetachKind.BUSY)
        stream, stdin = self._process.stdout, self._process.stdin
        if stdin.inflight is not None:
            try:
                await asyncio.wait_for(asyncio.shield(stdin.inflight), timeout)
            except TimeoutError:
                return DetachOutcome(DetachKind.BUSY)
        if self.state is not KeptRunState.ATTACHED:
            return DetachOutcome(DetachKind.LOST if self.state is KeptRunState.LOST else DetachKind.NOT_ATTACHED)
        stream.pause()
        if stream.eof_delivered:
            stream.resume()
            return DetachOutcome(DetachKind.FINISHING)
        try:
            await asyncio.wait_for(stream.idle.wait(), timeout)
            if self.state is not KeptRunState.ATTACHED:
                stream.resume()
                return DetachOutcome(DetachKind.LOST if self.state is KeptRunState.LOST else DetachKind.NOT_ATTACHED)
            if stream._eof:
                stream.resume()
                return DetachOutcome(DetachKind.FINISHING)
            # A write dropped while waiting makes the offset run ahead of what is stored; a consumer let through the
            # output gate meanwhile is handing on what it held.
            if self._ending or stdin.inflight is not None or not self.clean or not stream.idle.is_set():
                stream.resume()
                return DetachOutcome(DetachKind.BUSY)
            # A second restart must retain the prefix persisted before this replay began.
            consumed = max(stream.delivered - stream.held, stream.replay_until or 0)
            record = {"format": 1, "epoch": epoch, "consumed": {"stdout": consumed},
                      "stdin_offset": stdin.offset, "at": datetime.now(timezone.utc).isoformat()}
            if guarded:
                # Checked and written with no await in between; a successor adopts only after reading a record,
                # so it cannot take the keeper over between the check and the write.
                if not self._still_ours(epoch):
                    stream.resume()
                    return DetachOutcome(DetachKind.SUPERSEDED)
                try:
                    _create_json(self.run_dir / keeper.DETACH, record)
                except FileExistsError:
                    stream.resume()
                    return DetachOutcome(DetachKind.SUPERSEDED)
            else:
                keeper.write_json(self.run_dir / keeper.DETACH, record)
            stream.handed_off = True
        except (TimeoutError, OSError):
            stream.resume()
            return DetachOutcome(DetachKind.BUSY)
        except BaseException:
            stream.resume()
            raise
        self.state = KeptRunState.DETACHED
        await self._client.close()
        if not output_gate.paused():
            # While output is paused the client holds its queued callbacks at the gate, and once detached each of
            # them is a no-op: waiting for them would last as long as the pause.
            await self._client.wait_closed()
        return DetachOutcome(DetachKind.DETACHED, consumed)

    async def end(self):
        if self._file_mode:
            return
        if self.state in (KeptRunState.DETACHED, KeptRunState.ENDED, KeptRunState.FENCED):
            return
        if self._ending:
            return
        self._ending = True
        interrupted = False
        try:
            if self.state == KeptRunState.STARTING:
                process = self._keeper_process
                if process is not None:
                    if process.returncode is None:
                        with contextlib.suppress(ProcessLookupError):
                            process.terminate()
                    try:
                        await asyncio.wait_for(process.wait(), 10)
                    except TimeoutError:
                        if self.state in (KeptRunState.FENCED, KeptRunState.DETACHED):
                            return
                        with contextlib.suppress(ProcessLookupError):
                            process.kill()
                        await process.wait()
                        await self._end_orphan()
            elif self.state == KeptRunState.ATTACHED and self._process.returncode is None:
                try:
                    exit_code, sig = await self._client.end(timeout=15)
                    self._exited(exit_code, sig)
                except Exception:
                    # Deliver the queued notifications before judging the exit.
                    await self._client.close()
                    await self._client.wait_closed()
                    settled = await self._take_exit(ending=True)
                    if not settled and self._active() and self._process.returncode is None:
                        self.state = KeptRunState.LOST
                        self._finished.set()
                        await self._end_orphan()
            await self._client.close()
            await self._client.wait_closed()
            if self._keeper_process is not None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._keeper_process.wait(), 10)
        except asyncio.CancelledError:
            interrupted = True
            raise
        except Exception:
            logger.exception("could not end %s", self._label)
        finally:
            # Preserve LOST so wait() cannot mistake a missing supervisor for a normal exit.
            # A cancellation before the exit is known must not publish ENDED. The next end()
            # can still stop the child, and wait() must not report an exit that was not observed.
            preserved = self.state in (KeptRunState.LOST, KeptRunState.FENCED, KeptRunState.DETACHED)
            if interrupted and self._process.returncode is None and not preserved:
                self._finished.set()
            elif not preserved:
                self.state = KeptRunState.ENDED
            self._process.stdout.feed_eof(self._process.stdout.offset)
            self._ending = False

    async def wait(self) -> int:
        await self._finished.wait()
        if self.state == KeptRunState.LOST or self._process.returncode is None:
            raise KeeperLost("the run's keeper process ended unexpectedly")
        # The result publisher may release the logs as soon as wait returns.
        # Drain final callbacks and reap the keeper before allowing that removal.
        await self._client.wait_closed()
        if self._keeper_process is not None:
            await self._keeper_process.wait()
        return self._process.returncode or 0

    async def error_output(self) -> str:
        try:
            with (self.run_dir / keeper.STDERR).open("rb") as source:
                return source.read(65536).decode("utf-8", errors="replace")
        except FileNotFoundError:
            return ""

    def dropped_input(self):
        return []

    def fence(self):
        self.state = KeptRunState.FENCED
        writer = self._client._writer
        if writer is not None:
            writer.transport.abort()
        self._process.stdout.feed_eof(self._process.stdout.offset)

    def release(self):
        if self._owns_dir and self.state not in (KeptRunState.DETACHED, KeptRunState.FENCED):
            shutil.rmtree(self.run_dir, ignore_errors=True)
            self._owns_dir = False
