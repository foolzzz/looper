"""Duplex live worker Chat-mode session adapters across all Looper runtimes.

Keeps runtime command construction and protocol bridging strictly inside
``looper/agents/runtimes/`` so ``LiveWorkerPool`` works against a single
provider-neutral ``LiveChatSession`` interface.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ..claude_cli import ResidentClaude
from . import ADAPTERS, Capability
from .acp_resident import AcpResidentSession, FallbackAcpResidentSession
from .channel import DeliveryResult
from .codex_steer import CodexAppServerSession

logger = logging.getLogger(__name__)


@dataclass
class LiveTurnResult:
    """Normalized outcome of one turn on a live worker session."""

    outcome: str = "succeeded"  # "succeeded" | "failed"
    summary: str = ""
    session_id: str | None = None
    cached_input_tokens: int = 0
    total_input_tokens: int = 0
    interrupted: bool = False
    error: str | None = None
    files_modified: list[str] = field(default_factory=list)


class LiveChatSession(Protocol):
    """Provider-neutral duplex live worker session interface."""

    transport_mode: str  # "duplex_chat" | "per_turn_fallback"
    runtime_type: str

    @property
    def session_id(self) -> str | None: ...

    @property
    def can_steer(self) -> bool: ...

    async def start(self) -> None: ...

    async def run_turn(
        self,
        prompt: str,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> LiveTurnResult: ...

    async def steer(self, text: str) -> DeliveryResult: ...

    async def interrupt(self) -> bool: ...

    async def stop(self) -> None: ...


def _extract_tokens(event: Mapping[str, Any]) -> tuple[int, int]:
    """Return ``(cached_input_tokens, total_input_tokens)`` from a result or usage event."""
    usage = event.get("usage")
    if not isinstance(usage, Mapping):
        return 0, 0
    cached = int(
        usage.get("cache_read_input_tokens")
        or usage.get("cached_input_tokens")
        or usage.get("cachedReadTokens")
        or 0
    )
    raw_in = int(usage.get("input_tokens") or usage.get("inputTokens") or 0)
    cache_create = int(
        usage.get("cache_creation_input_tokens")
        or usage.get("cache_write_input_tokens")
        or usage.get("cachedWriteTokens")
        or 0
    )
    total = raw_in + cached + cache_create if raw_in and cached and raw_in < cached else max(raw_in, raw_in + cache_create)
    if cached > total:
        total = cached + raw_in
    return max(0, cached), max(0, total)


def _extract_result_text(event: Mapping[str, Any]) -> str:
    text = event.get("result")
    if isinstance(text, str) and text.strip():
        return text.strip()
    return ""


class ClaudeLiveSession:
    """Duplex ``stream-json`` live session over ``ResidentClaude``."""

    transport_mode = "duplex_chat"
    runtime_type = "claude-code"

    def __init__(
        self,
        *,
        label: str,
        command: list[str],
        cwd: str,
        env: Mapping[str, str] | None,
        signature: Any,
        resume_session_id: str | None = None,
        resume_args: list[str] | None = None,
    ) -> None:
        self._resident = ResidentClaude(label=label)
        self._command = list(command)
        self._cwd = cwd
        self._env = dict(env) if env is not None else None
        self._signature = signature
        self._resume_session_id = resume_session_id
        self._resume_args = list(resume_args or ())
        self._session_id: str | None = resume_session_id

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def can_steer(self) -> bool:
        return True

    async def start(self) -> None:
        if self._resident.started:
            return
        cmd = [*self._command, *self._resume_args] if (self._resume_session_id and self._resume_args) else list(self._command)
        await self._resident.start(cmd, cwd=self._cwd, signature=self._signature, env=self._env)

    async def run_turn(
        self,
        prompt: str,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> LiveTurnResult:
        await self.start()
        cached_tokens = 0
        total_tokens = 0
        last_text = ""

        async def _collect(event: dict[str, Any]) -> None:
            nonlocal cached_tokens, total_tokens, last_text
            sid = event.get("session_id")
            if isinstance(sid, str) and sid:
                self._session_id = sid
            c, t = _extract_tokens(event)
            if t > 0:
                cached_tokens = max(cached_tokens, c)
                total_tokens = max(total_tokens, t)
            if event.get("type") == "assistant":
                msg = event.get("message")
                if isinstance(msg, Mapping):
                    for block in msg.get("content") or ():
                        if isinstance(block, Mapping) and block.get("type") == "text" and isinstance(block.get("text"), str):
                            last_text = block["text"]
            await on_event(event)

        turn = await self._resident.run_turn(prompt, _collect)
        result_event = turn.result_event or {}
        if isinstance(result_event.get("session_id"), str) and result_event["session_id"]:
            self._session_id = result_event["session_id"]
        c, t = _extract_tokens(result_event)
        if t > 0:
            cached_tokens = max(cached_tokens, c)
            total_tokens = max(total_tokens, t)
        elif turn.usage is not None:
            cached_tokens = max(cached_tokens, int(getattr(turn.usage, "cache_read_input_tokens", 0) or 0))
            in_tok = int(getattr(turn.usage, "input_tokens", 0) or 0)
            total_tokens = max(total_tokens, in_tok + cached_tokens)
        is_error = bool(result_event.get("is_error"))
        summary = _extract_result_text(result_event) or last_text
        errors = result_event.get("errors")
        err_msg = "; ".join(str(e) for e in errors) if isinstance(errors, list) and errors else None
        return LiveTurnResult(
            outcome="failed" if is_error else "succeeded",
            summary=summary,
            session_id=self._session_id,
            cached_input_tokens=cached_tokens,
            total_input_tokens=total_tokens,
            interrupted=turn.stopped is not None,
            error=err_msg,
        )

    async def steer(self, text: str) -> DeliveryResult:
        if not self._resident.started:
            return DeliveryResult.REJECTED
        try:
            merged = await self._resident.write_mid_turn(text)
            return DeliveryResult.ACCEPTED if merged else DeliveryResult.REJECTED
        except Exception:
            logger.debug("ClaudeLiveSession mid-turn steer failed", exc_info=True)
            return DeliveryResult.REJECTED

    async def interrupt(self) -> bool:
        if not self._resident.started:
            return False
        stopped = await self._resident.interrupt()
        return stopped is not None

    async def stop(self) -> None:
        await self._resident.stop()


class CodexLiveSession:
    """Duplex JSON-RPC live session over persistent ``codex app-server``."""

    transport_mode = "duplex_chat"

    def __init__(self, app_session: CodexAppServerSession, *, runtime_type: str = "codex") -> None:
        self._app = app_session
        self.runtime_type = runtime_type

    @property
    def session_id(self) -> str | None:
        return self._app.session_id

    @property
    def can_steer(self) -> bool:
        return True

    async def start(self) -> None:
        await self._app.start()

    async def run_turn(
        self,
        prompt: str,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> LiveTurnResult:
        cached_tokens = 0
        total_tokens = 0
        last_text = ""
        is_error = False
        err_msg: str | None = None
        interrupted = False

        async for event in self._app.run_turn(prompt):
            c, t = _extract_tokens(event)
            if t > 0:
                cached_tokens = max(cached_tokens, c)
                total_tokens = max(total_tokens, t)
            if event.get("type") == "assistant":
                msg = event.get("message")
                if isinstance(msg, Mapping):
                    for block in msg.get("content") or ():
                        if isinstance(block, Mapping) and block.get("type") == "text" and isinstance(block.get("text"), str):
                            last_text = block["text"]
            elif event.get("type") == "result":
                is_error = bool(event.get("is_error"))
                if res_text := _extract_result_text(event):
                    last_text = res_text
                errors = event.get("errors")
                if isinstance(errors, list) and errors:
                    err_msg = "; ".join(str(e) for e in errors)
                    if "interrupted" in err_msg.lower():
                        interrupted = True
            await on_event(event)

        return LiveTurnResult(
            outcome="failed" if is_error else "succeeded",
            summary=last_text,
            session_id=self._app.session_id,
            cached_input_tokens=cached_tokens,
            total_input_tokens=total_tokens,
            interrupted=interrupted,
            error=err_msg,
        )

    async def steer(self, text: str) -> DeliveryResult:
        return await self._app.steer(text)

    async def interrupt(self) -> bool:
        return await self._app.interrupt()

    async def stop(self) -> None:
        await self._app.stop()


class AcpLiveSession:
    """Live session over ``AcpResidentSession`` (native overlapping ``session/prompt`` steer for ``agy``)."""

    transport_mode = "duplex_chat"

    def __init__(
        self,
        resident: AcpResidentSession | FallbackAcpResidentSession,
        *,
        runtime_type: str,
        command: list[str],
        cwd: str,
        env: Mapping[str, str] | None,
        signature: Any,
        resume_session_id: str | None = None,
        resume_args: list[str] | None = None,
    ) -> None:
        self._resident = resident
        self.runtime_type = runtime_type
        self._command = list(command)
        self._cwd = cwd
        self._env = dict(env) if env is not None else None
        self._signature = signature
        self._resume_session_id = resume_session_id
        self._resume_args = list(resume_args or ())
        self._session_id: str | None = resume_session_id

    @property
    def _acp(self) -> AcpResidentSession | None:
        if isinstance(self._resident, AcpResidentSession):
            return self._resident
        inner = getattr(self._resident, "_acp", None)
        return inner if isinstance(inner, AcpResidentSession) else None

    @property
    def session_id(self) -> str | None:
        acp = self._acp
        if acp is not None and acp.session_id:
            self._session_id = acp.session_id
        return self._session_id

    @property
    def can_steer(self) -> bool:
        acp = self._acp
        return bool(acp is not None and acp.can_steer)

    async def start(self) -> None:
        if self._resident.started:
            return
        cmd = [*self._command, *self._resume_args] if (self._resume_session_id and self._resume_args) else list(self._command)
        await self._resident.start(cmd, cwd=self._cwd, signature=self._signature, env=self._env)

    async def run_turn(
        self,
        prompt: str,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> LiveTurnResult:
        await self.start()
        cached_tokens = 0
        total_tokens = 0
        last_text = ""

        async def _collect(event: dict[str, Any]) -> None:
            nonlocal cached_tokens, total_tokens, last_text
            sid = event.get("session_id")
            if isinstance(sid, str) and sid:
                self._session_id = sid
            c, t = _extract_tokens(event)
            if t > 0:
                cached_tokens = max(cached_tokens, c)
                total_tokens = max(total_tokens, t)
            if event.get("type") == "assistant":
                msg = event.get("message")
                if isinstance(msg, Mapping):
                    for block in msg.get("content") or ():
                        if isinstance(block, Mapping) and block.get("type") == "text" and isinstance(block.get("text"), str):
                            last_text = block["text"]
            await on_event(event)

        turn = await self._resident.run_turn(prompt, _collect)
        result_event = turn.result_event or {}
        if isinstance(result_event.get("session_id"), str) and result_event["session_id"]:
            self._session_id = result_event["session_id"]
        c, t = _extract_tokens(result_event)
        if t > 0:
            cached_tokens = max(cached_tokens, c)
            total_tokens = max(total_tokens, t)
        is_error = bool(result_event.get("is_error"))
        summary = _extract_result_text(result_event) or last_text
        errors = result_event.get("errors")
        err_msg = "; ".join(str(e) for e in errors) if isinstance(errors, list) and errors else None
        return LiveTurnResult(
            outcome="failed" if is_error else "succeeded",
            summary=summary,
            session_id=self.session_id,
            cached_input_tokens=cached_tokens,
            total_input_tokens=total_tokens,
            interrupted=turn.stopped is not None,
            error=err_msg,
        )

    async def steer(self, text: str) -> DeliveryResult:
        acp = self._acp
        if acp is None or not acp.can_steer:
            return DeliveryResult.REJECTED
        return await acp.steer(text)

    async def interrupt(self) -> bool:
        stopped = await self._resident.interrupt()
        return stopped is not None

    async def stop(self) -> None:
        await self._resident.stop()


class ResidentFallbackLiveSession:
    """Generic resident/per-turn fallback wrapper for runtimes without native duplex steering."""

    def __init__(
        self,
        resident: Any,
        *,
        runtime_type: str,
        command: list[str],
        cwd: str,
        env: Mapping[str, str] | None,
        signature: Any,
        transport_mode: str = "per_turn_fallback",
        resume_session_id: str | None = None,
        resume_args: list[str] | None = None,
    ) -> None:
        self._resident = resident
        self.runtime_type = runtime_type
        self.transport_mode = transport_mode
        self._command = list(command)
        self._cwd = cwd
        self._env = dict(env) if env is not None else None
        self._signature = signature
        self._resume_session_id = resume_session_id
        self._resume_args = list(resume_args or ())
        self._session_id: str | None = resume_session_id

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def can_steer(self) -> bool:
        return hasattr(self._resident, "steer") and bool(getattr(self._resident, "can_steer", False))

    async def start(self) -> None:
        if getattr(self._resident, "started", False):
            return
        cmd = [*self._command, *self._resume_args] if (self._resume_session_id and self._resume_args) else list(self._command)
        await self._resident.start(cmd, cwd=self._cwd, signature=self._signature, env=self._env)

    async def run_turn(
        self,
        prompt: str,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> LiveTurnResult:
        await self.start()
        cached_tokens = 0
        total_tokens = 0
        last_text = ""

        async def _collect(event: dict[str, Any]) -> None:
            nonlocal cached_tokens, total_tokens, last_text
            sid = event.get("session_id")
            if isinstance(sid, str) and sid:
                self._session_id = sid
            c, t = _extract_tokens(event)
            if t > 0:
                cached_tokens = max(cached_tokens, c)
                total_tokens = max(total_tokens, t)
            if event.get("type") == "assistant":
                msg = event.get("message")
                if isinstance(msg, Mapping):
                    for block in msg.get("content") or ():
                        if isinstance(block, Mapping) and block.get("type") == "text" and isinstance(block.get("text"), str):
                            last_text = block["text"]
            await on_event(event)

        turn = await self._resident.run_turn(prompt, _collect)
        result_event = turn.result_event or {}
        if isinstance(result_event.get("session_id"), str) and result_event["session_id"]:
            self._session_id = result_event["session_id"]
        c, t = _extract_tokens(result_event)
        if t > 0:
            cached_tokens = max(cached_tokens, c)
            total_tokens = max(total_tokens, t)
        is_error = bool(result_event.get("is_error"))
        summary = _extract_result_text(result_event) or last_text
        errors = result_event.get("errors")
        err_msg = "; ".join(str(e) for e in errors) if isinstance(errors, list) and errors else None
        return LiveTurnResult(
            outcome="failed" if is_error else "succeeded",
            summary=summary,
            session_id=self._session_id,
            cached_input_tokens=cached_tokens,
            total_input_tokens=total_tokens,
            interrupted=turn.stopped is not None,
            error=err_msg,
        )

    async def steer(self, text: str) -> DeliveryResult:
        if self.can_steer:
            return await self._resident.steer(text)
        return DeliveryResult.REJECTED

    async def interrupt(self) -> bool:
        if hasattr(self._resident, "interrupt"):
            stopped = await self._resident.interrupt()
            return stopped is not None
        return False

    async def stop(self) -> None:
        if hasattr(self._resident, "stop"):
            await self._resident.stop()


def build_live_session(
    *,
    launch: Any,
    work_dir: str,
    prompt_file: Path,
    label: str,
    signature: str,
    resume_session_id: str | None = None,
    session_dir: Path | None = None,
) -> LiveChatSession:
    """Build a duplex ``LiveChatSession`` for ``launch`` using its registered runtime adapter."""
    profile = launch.profile
    runtime_type = str(profile.runtime.type)
    adapter = ADAPTERS.get(runtime_type) or launch.runtime
    executable = profile.runtime.executable or adapter.default_executable
    env = adapter.environment(launch)

    if runtime_type == "claude-code":
        command = adapter.resident_command(executable, cwd=work_dir, prompt_file=prompt_file, launch=launch)
        resume_args = adapter.resume_args(resume_session_id) if resume_session_id else []
        return ClaudeLiveSession(
            label=label,
            command=command,
            cwd=work_dir,
            env=env,
            signature=signature,
            resume_session_id=resume_session_id,
            resume_args=resume_args,
        )

    if runtime_type in ("codex", "coco"):
        if getattr(launch, "steers", False) and hasattr(adapter, "steer_command"):
            command = adapter.steer_command(
                executable,
                cwd=work_dir,
                prompt_file=prompt_file,
                launch=launch,
                session_dir=session_dir,
            )
            app_session = CodexAppServerSession(
                command,
                cwd=work_dir,
                model=launch.model,
                effort=launch.effort,
                keep_session=True,
                runtime=runtime_type,
                env=env,
                resume_session_id=resume_session_id,
            )
            return CodexLiveSession(app_session, runtime_type=runtime_type)

    command = adapter.resident_command(executable, cwd=work_dir, prompt_file=prompt_file, launch=launch)
    resume_args = (
        adapter.resume_args(resume_session_id)
        if (resume_session_id and Capability.RESUME in adapter.capabilities)
        else []
    )
    resident = adapter.resident_session(label)
    if isinstance(resident, (AcpResidentSession, FallbackAcpResidentSession)):
        return AcpLiveSession(
            resident,
            runtime_type=runtime_type,
            command=command,
            cwd=work_dir,
            env=env,
            signature=signature,
            resume_session_id=resume_session_id,
            resume_args=resume_args,
        )
    transport_mode = "duplex_chat" if runtime_type in ("dsh", "pi", "omp") else "per_turn_fallback"
    return ResidentFallbackLiveSession(
        resident,
        runtime_type=runtime_type,
        command=command,
        cwd=work_dir,
        env=env,
        signature=signature,
        transport_mode=transport_mode,
        resume_session_id=resume_session_id,
        resume_args=resume_args,
    )
