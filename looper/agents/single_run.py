"""One run of a prompt in a process of its own, bounded: a consult's (``consult``) and the processor's
(``processor``).

- **One deadline** covers writing the prompt, reading the reply and waiting for the process to exit.
- **The spend cap** stops the run once its recorder's usage passes the run's cap at its provider's prices
  (``ClaudeRunRecorder.cap_stop``), besides a runtime's own cap in its launch flags; the owner checks the recorded
  cost against its cap afterwards.
- **The process tree** is read every ``TREE_WATCH_SEC`` while the run goes on and again before the result is
  recorded, and ended on every exit, success included; the run's own process group is signalled. A child that calls
  ``setsid`` between two reads and whose parent then exits is not found (a known limit).
- **stderr** is drained, a short tail kept for the record's error, but for a ``quiet`` run (one given other people's
  text, which what it writes may repeat): its record's error is only what happened, and its output only a successful
  result's.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from . import dsh_key_handoff, failures, proc_tree
from .secret_text import scrub_text, scrub_value

if TYPE_CHECKING:
    from .agent_settings import Launch
    from .claude_cli import ClaudeRunRecorder

TREE_WATCH_SEC = 0.2  # how often a running process's tree is read
PIPE_DRAIN_SEC = 1.5  # how long a run drains stdout/exit after a final result or process exit
# What is kept of the result of a turn a prompt hook blocked, whose text echoes the prompt: its typed fields only.
BLOCKED_RESULT_FIELDS = ("type", "subtype", "is_error", "duration_ms", "duration_api_ms", "num_turns", "session_id",
                         "total_cost_usd", "usage", "modelUsage", "stop_reason", "uuid")
STDERR_TAIL_CHARS = 2000


async def _exited(process: asyncio.subprocess.Process) -> None:
    """Return once ``process`` has exited, without waiting for inherited pipes to reach EOF."""
    while process.returncode is None:
        await asyncio.sleep(0.01)


def _close_pipes(process: asyncio.subprocess.Process) -> None:
    """Release pipe readers when a surviving descendant keeps inherited pipes open past the drain window."""
    transport = getattr(process, "_transport", None)
    if transport is None or not hasattr(transport, "get_pipe_transport"):
        return
    for fd in (0, 1, 2):
        pipe = transport.get_pipe_transport(fd)
        if pipe is not None:
            pipe.close()


class StartFailed(Exception):
    """The run's process could not be started (its record is closed with why)."""


def unsuccessful(result: Mapping[str, Any], *, errors: bool = True) -> str | None:
    """Why a result must not be taken as the run's answer, e.g. a runtime that kept a valid final from a failed
    exit; with ``errors`` False, without the errors' own text."""
    if result.get("is_error"):
        if not errors:
            return "its run ended in error"
        return "its run ended in error: " + "; ".join(str(e) for e in result.get("errors") or []) [:300]
    if result.get("subtype") not in (None, "success"):
        return f"its run ended as {result.get('subtype')}, not success"
    return None


def _project_no_tools_event(launch: Launch, event: Mapping[str, Any]) -> dict[str, Any]:
    """Scrub a tool-less DSH event before it is recorded or returned. Other events are copied unchanged."""
    projected = dict(event)
    if not launch.no_tools or launch.profile.runtime.type != "dsh":
        return projected
    key = launch.profile.provider.api_key
    if not isinstance(key, str) or not key:
        return projected
    cleaned = scrub_value(projected, (key,))
    return cleaned if isinstance(cleaned, dict) else projected


def _scrub_no_tools_record(launch: Launch, error: str | None,
                           result: dict[str, Any] | None) -> tuple[str | None, dict[str, Any] | None]:
    """Scrub a tool-less DSH record before it is stored. Other launches are returned unchanged."""
    if not launch.no_tools or launch.profile.runtime.type != "dsh":
        return error, result
    key = launch.profile.provider.api_key
    if not isinstance(key, str) or not key:
        return error, result
    secrets = (key,)
    if error:
        error = scrub_text(error, secrets)
    if result is not None:
        cleaned = dict(result)
        if "errors" in cleaned:
            cleaned["errors"] = scrub_value(cleaned["errors"], secrets)
        if "stop_reason" in cleaned:
            cleaned["stop_reason"] = scrub_value(cleaned["stop_reason"], secrets)
        result = cleaned
    return error, result


class Finished(NamedTuple):
    result: dict[str, Any] | None  # the run's last result event; None when it gave none
    started: bool  # whether it began a session (Claude Code names it in its init event)
    timed_out: bool  # whether it ran over the deadline
    # Why a Claude Code prompt hook refused the turn (``claude_cli.prompt_block``), when one did: no model turn ran,
    # and its result, whose text echoes the prompt, is recorded and given with its typed fields only.
    blocked: str | None = None


async def run_once(recorder: ClaudeRunRecorder, command: list[str], *, cwd: str, prompt: str, launch: Launch,
                   timeout: float, what: str, label: str, quiet: bool = False,
                   on_process: Callable[[asyncio.subprocess.Process], Awaitable[None]] | None = None,
                   prompt_file: Path | None = None) -> Finished:
    """Run ``command`` in ``cwd`` with ``prompt`` as its one user turn, recording it with ``recorder`` (already
    started), which is closed however the run ends; ``what`` names the run in its record's errors (``the consult``),
    ``label`` in the log; ``quiet`` keeps what the process wrote out of the record (the module's notes). Raises
    ``StartFailed`` when the process does not start."""
    runtime = launch.runtime
    # Preparation raises the same OSError as a process that does not start, so it stays
    # inside this handler. A handoff already returned is still discarded below.
    env: dict[str, str] | None = None
    try:
        env = launch.environment()
        process = await proc_tree.spawn(*command, cwd=cwd, env=env,
                                        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                        stderr=asyncio.subprocess.PIPE)
    except OSError as exc:
        await recorder.finish(output_text=None, result_event=None, error=f"cannot start {what}: {exc}",
                              failure=failures.start_failure(exc))
        raise StartFailed(str(exc)) from None
    finally:
        # Take already consumed the token on the way into a live child. A launch that
        # raised before that still holds the key; drop it now. A later timer is a no-op.
        dsh_key_handoff.discard(env)
    recorder.track_pid(lambda: process.pid)
    assert process.stdin is not None and process.stdout is not None and process.stderr is not None
    result: dict[str, Any] | None = None
    started = False
    known: proc_tree.Tree = {}
    stderr_tail = ""
    blocked: str | None = None

    async def stderr() -> None:
        nonlocal stderr_tail
        while chunk := await process.stderr.read(8192):
            stderr_tail = (stderr_tail + chunk.decode(errors="replace"))[-STDERR_TAIL_CHARS:]

    draining = asyncio.create_task(stderr())

    async def watch_tree() -> None:
        # A parent that exits re-parents its children and nothing then links them to it, so the tree is kept
        # current while it runs.
        while process.returncode is None:
            known.update(await asyncio.to_thread(proc_tree.tree_of, process))
            await asyncio.sleep(TREE_WATCH_SEC)

    watching = asyncio.create_task(watch_tree())

    drain_deadline: float | None = None
    drain_timed_out = False
    agy_dir = (Path(command[command.index("--gemini-dir") + 1])
               if runtime.type == "agy" and "--gemini-dir" in command else None)
    use_dsh_acp = (
        runtime.type == "dsh"
        and getattr(runtime, "isolation_id", "") == "dsh-acp/v1"
        and not launch.no_tools
    )
    if runtime.type == "agy":
        channel = runtime.run_channel(process, launch=launch, cwd=cwd, session_dir=agy_dir, prompt_file=prompt_file)
    elif use_dsh_acp:
        dsh_dir = runtime.kept_session_dir(command)
        channel = runtime.run_channel(process, launch=launch, cwd=cwd, session_dir=dsh_dir, prompt_file=prompt_file)
    else:
        channel = None

    async def read() -> None:
        nonlocal result, started, known, blocked, drain_deadline, drain_timed_out
        from .claude_cli import prompt_block

        events = aiter(channel.events() if channel is not None
                       else runtime.parse_process(process, model=launch.model, launch=launch))
        exited = asyncio.create_task(_exited(process))
        loop = asyncio.get_running_loop()
        pipes_closed = False
        try:
            while True:
                next_event = asyncio.create_task(anext(events))
                try:
                    if drain_deadline is None:
                        if exited.done():
                            drain_deadline = loop.time() + PIPE_DRAIN_SEC
                        else:
                            done, _ = await asyncio.wait({next_event, exited}, return_when=asyncio.FIRST_COMPLETED)
                            if next_event not in done:
                                drain_deadline = loop.time() + PIPE_DRAIN_SEC
                    if not next_event.done() and drain_deadline is not None:
                        remaining = max(0.0, drain_deadline - loop.time())
                        done, _ = await asyncio.wait({next_event}, timeout=remaining)
                        if not done and process.returncode is not None and not pipes_closed and result is None:
                            # Main child exited while a descendant holds stdout/stderr open; close pipe readers so
                            # EOF-synthesizing streams (e.g. DSH) can emit their final result without hanging.
                            drain_timed_out = True
                            _close_pipes(process)
                            pipes_closed = True
                            done, _ = await asyncio.wait({next_event}, timeout=min(0.2, PIPE_DRAIN_SEC))
                        if not done:
                            drain_timed_out = True
                            next_event.cancel()
                            await asyncio.gather(next_event, return_exceptions=True)
                            break
                    try:
                        event = next_event.result()
                    except StopAsyncIteration:
                        break
                except BaseException:
                    if not next_event.done():
                        next_event.cancel()
                        await asyncio.gather(next_event, return_exceptions=True)
                    raise
                if (refused := prompt_block(event, cwd)) is not None:
                    blocked = refused.reason
                if blocked is not None and event.get("type") == "result":
                    event = {key: event[key] for key in BLOCKED_RESULT_FIELDS if key in event}
                event = _project_no_tools_event(launch, event)
                if event.get("type") == "result":
                    # Read before the record is awaited, which a stop may cut short.
                    known.update(await asyncio.to_thread(proc_tree.tree_of, process))
                await recorder.record(event)
                if (capped := recorder.cap_stop) is not None:
                    result = capped.result_event
                    if channel is not None:
                        channel.end_input()
                    await proc_tree.end(process, label=label)
                    return
                if event.get("type") == "system" and event.get("subtype") == "init":
                    started = True
                if event.get("type") == "result":
                    result = event
                    known.update(await proc_tree.begin_end(process))
                    if channel is not None:
                        channel.end_input()
                    elif not process.stdin.is_closing():
                        process.stdin.close()
        finally:
            if not exited.done():
                exited.cancel()
            await asyncio.gather(exited, return_exceptions=True)
            aclose = getattr(events, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except Exception:
                    pass

    async def run() -> None:
        if on_process is not None:
            await on_process(process)
        if channel is not None:
            await channel.start(prompt)
        else:
            try:
                await runtime.write_turn(process.stdin, prompt)
            except (BrokenPipeError, ConnectionResetError, RuntimeError):
                pass
        await read()
        # A live main process must still exit within the overall timeout; once it has exited, do not call
        # process.wait(), which blocks on inherited pipe EOF even after waitpid has reaped the child.
        if process.returncode is None:
            await _exited(process)

    error: str | None = None
    failure: failures.Failure | None = None
    try:
        try:
            await asyncio.wait_for(run(), timeout=timeout)
        except asyncio.TimeoutError:
            if result is None or process.returncode is None:
                error = f"{what} ran over {timeout:g} s"
                failure = failures.TIMED_OUT
                return Finished(None, started, True)
        if blocked is not None:
            error = f"a Claude Code hook blocked the prompt of {what}: {blocked}"
        elif result is None or result.get("is_error"):
            error = f"{what} gave no result"
    except BaseException:
        error = f"{what} was stopped"
        raise
    finally:
        try:
            if drain_timed_out and process.returncode is not None:
                _close_pipes(process)
            await proc_tree.end(process, label=label, known=known)
        finally:
            _close_pipes(process)
            for background in (draining, watching):
                if not background.done():
                    background.cancel()
            await asyncio.gather(draining, watching, return_exceptions=True)
            output = str((result or {}).get("result") or "") or None
            if quiet:
                output = output if result is not None and unsuccessful(result) is None else None
            elif error and stderr_tail:
                error += "\n" + stderr_tail
            error, result = _scrub_no_tools_record(launch, error, result)
            await recorder.finish(output_text=output, result_event=result, error=error, failure=failure)
    return Finished(result, started, False, blocked)
