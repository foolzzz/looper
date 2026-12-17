"""Channel registry: manages adapter lifecycle.

Outbound messages are addressed to a channel id (``channel-<type>`` or ``channel-<type>-<n>``) and each
adapter delivers what arrives on its own bus queue; the registry does not route
them a second time.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from .. import turn_metrics
from ..turn_metrics import ProactiveRef
from ..bus import MessageBus
from ..message import parse_channel_id
from ..task_notice import NotifyTarget
from ..ops.leads import for_group
from ..log_redaction import redact
from ..supervisor import cancel_tasks
from .base import ChannelAdapter, NotifyAnswer, PostOutcome, PostReceipt, notice_answer
from ..result_file_delivery import FileDeliveryResult, FileDeliveryStatus, file_size_bytes
from .proactive import store_body
from .chat_routing import (
    ManagerRouteInfo,
    RouteDecision,
    RoutingRuleInfo,
    RoutingSnapshot,
    load_active_routing_rules,
    load_all_manager_route_infos,
    load_manager_route_infos,
    load_snapshot,
    record_routing_event_safe,
)
from .lark_inbox import CatchupDropReason, CatchupState, UnhandledReason
from .lark_quote import QuoteRead, QuoteReader, QuoteRef, QuoteUnavailable
from .startup import ChannelStartState, transient
from .startup_gate import OutboundStartupGate

logger = logging.getLogger(__name__)


_CATCHUP_WARN_REASON_LABELS: dict[str, str] = {
    UnhandledReason.TOO_OLD.value: "Lark catch-up skipped (too_old)",
    CatchupDropReason.STALE.value: "Lark catch-up skipped (stale)",
    CatchupDropReason.BOUNDARY_EXPIRED.value: "Lark catch-up skipped (boundary_expired)",
}


def _catchup_window_grade(state: str, reason: str | None) -> tuple[str, str, str]:
    """Return ``(status, label, fix)`` for one catch-up window, graded by its typed reason."""
    if state != CatchupState.DROPPED.value:
        return "warn", "Lark catch-up pending retry", "Looper will retry this window automatically."
    if reason in _CATCHUP_WARN_REASON_LABELS:
        return "warn", _CATCHUP_WARN_REASON_LABELS[reason], "Check the chat and forward any messages you still need to Looper."
    if reason == CatchupDropReason.TOO_LARGE.value:
        return "fail", "Lark catch-up message too large (too_large)", "Ask the sender to send the message in smaller parts."
    label = f"Lark catch-up dropped ({reason})" if reason else "Lark catch-up dropped"
    return "fail", label, "Check the chat and forward any missed messages to Looper."


def _catchup_record_grade(reason: str, detail: str) -> tuple[str, str, str]:
    """Return ``(status, label, fix)`` for one unhandled catch-up record, graded by its typed reason."""
    if reason in _CATCHUP_WARN_REASON_LABELS:
        return "warn", _CATCHUP_WARN_REASON_LABELS[reason], "Forward any messages you still need to Looper."
    label = f"Lark catch-up dropped ({detail})" if detail and detail != reason else "Lark catch-up dropped"
    return "fail", label, "Forward any you still need to Looper, then acknowledge this item in Needs you."


class ChannelRegistry:
    """Manages channel adapter lifecycle."""

    def __init__(self, bus: MessageBus, *, runtime_root: Path | None = None, claude_bin: str = "claude") -> None:
        self._bus = bus
        self._runtime_root = runtime_root or getattr(bus, "runtime_root", None)
        self._claude_bin = claude_bin
        self.outbound_gate: OutboundStartupGate | None = None
        self._channels: dict[str, ChannelAdapter] = {}
        self._routing: dict[str, RoutingSnapshot] = {}
        self._manager_info_cache: dict[str, ManagerRouteInfo] | None = None
        self._all_manager_infos_cache: tuple[ManagerRouteInfo, ...] | None = None
        self._manager_info_gen = 0
        self._routing_rules_cache: tuple[RoutingRuleInfo, ...] | None = None
        self._routing_rules_gen = 0
        self._mutation_locks: dict[str, asyncio.Lock] = {}
        self._starts: dict[str, ChannelStartState] = {}
        self._retries: dict[str, asyncio.Task[None]] = {}
        self._start_lock = asyncio.Lock()
        self._stopping = False
        self.down_checks: list[dict[str, str]] = []
        self._deliveries: dict[str, list[tuple[datetime, bool]]] = {}

    _retry_wait = staticmethod(asyncio.sleep)
    _delivery_clock = staticmethod(lambda: datetime.now(timezone.utc))

    def record_delivery(self, channel_id: str, success: bool) -> None:
        """Observe an actual send result without changing the send's return value or logging."""
        self._deliveries.setdefault(channel_id, []).append((self._delivery_clock(), success))

    def delivery_events(self, channel_id: str) -> list[tuple[datetime, bool]]:
        return list(self._deliveries.get(channel_id, ()))

    def acknowledge_deliveries(self, channel_id: str, count: int) -> None:
        del self._deliveries.setdefault(channel_id, [])[:count]

    def start_state(self, channel_id: str) -> ChannelStartState | None:
        state = self._starts.get(channel_id)
        return dict(state) if state is not None else None

    def start_checks(self) -> list[dict[str, str]]:
        return [{"id": f"channel:{channel_id}", "label": f"Channel {channel_id}",
                 "status": "fail" if state["state"] == "failed" else "warn",
                 "detail": f"{state['state']}: {state['last_error'] or ''}; next attempt: {state['next_attempt_at']}",
                 "fix": "Check Settings → Channels and the channel's credentials or transport."}
                for channel_id, state in self._starts.items() if state["state"] != "running"] + self.down_checks \
            + self.catchup_checks() + (self.outbound_gate.checks() if self.outbound_gate else [])

    def catchup_checks(self) -> list[dict[str, str]]:
        checks = []
        for channel in self.list_channels():
            for window in channel.get("catchup", {}).get("windows", []):
                if window.get("record_id"):
                    continue  # reported through its record below
                state, chat, start = window["state"], window["chat_id"], window["start"]
                reason = window["reason"]
                status, label, fix = _catchup_window_grade(state, reason)
                times = [datetime.fromtimestamp(window[key], timezone.utc).isoformat() for key in ("start", "end")]
                unknown_chat = (reason in (CatchupDropReason.TOO_LARGE.value, CatchupDropReason.FETCH_FAILED.value)
                                or str(window.get("note") or "").startswith("message_id="))
                checks.append({
                    "id": f"lark_catchup:{channel['channel_id']}:{chat}:{window.get('thread_id', '')}:{start}:{state}:{reason}",
                    "label": label,
                    "status": status,
                    "detail": f"{chat or ('Unknown chat' if unknown_chat else 'Chat discovery')}{'/' + window['thread_id'] if window.get('thread_id') else ''}: {times[0]} – {times[1]}; {state}; "
                              f"attempts={window['attempts']}; {reason or ''}"
                              + (f"; {window['note']}" if window.get("note") else ""),
                    "fix": fix,
                })
            for record in channel.get("catchup", {}).get("unhandled", []):
                times = [datetime.fromtimestamp(record[key], timezone.utc).isoformat() for key in ("oldest", "newest")]
                count = record["message_count"]
                reason = record["reason"]
                record_detail = str(record.get("detail") or "")
                status, label, fix = _catchup_record_grade(reason, record_detail)
                reason_text = f"{reason} ({record_detail})" if record_detail and record_detail != reason else reason
                unknown_chat = record_detail in (
                    CatchupDropReason.TOO_LARGE.value,
                    CatchupDropReason.FETCH_FAILED.value,
                )
                chat_label = (
                    record["chat_name"]
                    or record["chat_id"]
                    or ("Unknown chat" if unknown_chat else "Chat discovery")
                )
                checks.append({
                    "id": f"lark_catchup:{channel['channel_id']}:record:{record['record_id']}",
                    "label": label,
                    "status": status,
                    "detail": f"{chat_label}: "
                              f"{'an unknown number of' if count is None else count} messages not handled, "
                              f"{times[0]} – {times[1]}; {reason_text}",
                    "fix": fix,
                })
        return checks

    async def start_bot(self, channel_id: str, start: Callable[[bool], Awaitable[bool]]) -> None:
        """Try once on startup; own one retry loop per failed enabled channel until shutdown/disable.

        The callback reloads saved settings on retries and returns False if the row is gone or disabled.
        All attempts share one lock so two recovering rows cannot claim the same bot.
        """
        if self._stopping or channel_id in self._retries:
            return

        async def attempt(retry: bool, delay: float) -> float | None:
            async with self._start_lock:
                self._starts[channel_id] = {"state": "starting", "last_error": None, "next_attempt_at": None}
                try:
                    if not await start(retry):
                        self._starts.pop(channel_id, None)
                        return None
                except Exception as exc:
                    delay = delay if transient(exc) else 600
                    self._starts[channel_id] = {
                        "state": "retrying" if transient(exc) else "failed", "last_error": redact(str(exc)),
                        "next_attempt_at": (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()}
                    logger.warning("%s start failed; retry in %s s: %s", channel_id, delay, exc)
                    return delay
                self._starts[channel_id] = {"state": "running", "last_error": None, "next_attempt_at": None}
                return None

        delay = await attempt(False, 30)
        if delay is None:
            return

        async def retry() -> None:
            nonlocal delay
            try:
                while delay is not None and not self._stopping:
                    await self._retry_wait(delay)
                    delay = await attempt(True, min(delay * 2, 600))
            finally:
                self._retries.pop(channel_id, None)

        self._retries[channel_id] = asyncio.create_task(retry(), name=f"channel-start:{channel_id}")

    async def cancel_start(self, channel_id: str) -> None:
        task = self._retries.pop(channel_id, None)
        if task is not None:
            await cancel_tasks([task])
            # A disable can race a retry that just finished registering an adapter.
            await self.unregister(channel_id)
        self._starts.pop(channel_id, None)

    def mutation_lock(self, channel_id: str) -> asyncio.Lock:
        return self._mutation_locks.setdefault(channel_id, asyncio.Lock())

    def configure_routing(self, *, runtime_root: Path | None = None, claude_bin: str = "claude") -> None:
        """Configure L4 router execution context after construction."""
        if runtime_root is not None:
            self._runtime_root = runtime_root
        self._claude_bin = claude_bin

    def bindings_changed(self, channel_id: str, snapshot: RoutingSnapshot) -> None:
        """Total, synchronous publication: no I/O, callbacks or adapter dependency."""
        self._routing[channel_id] = snapshot

    def invalidate_manager_info(self) -> None:
        """Clear cached Manager routing metadata after any committed Manager definition change."""
        self._manager_info_gen += 1
        self._manager_info_cache = None
        self._all_manager_infos_cache = None

    def invalidate_routing_rules(self) -> None:
        """Atomically drop cached R2 routing rules after any committed routing_rules mutation."""
        self._routing_rules_gen += 1
        self._routing_rules_cache = None

    async def load_routing_rules(self) -> Sequence[RoutingRuleInfo]:
        gen = self._routing_rules_gen
        cached = self._routing_rules_cache
        if cached is not None:
            return cached
        loaded = tuple(await load_active_routing_rules())
        if gen == self._routing_rules_gen:
            self._routing_rules_cache = loaded
        return loaded

    async def load_all_manager_infos(self) -> Sequence[ManagerRouteInfo]:
        gen = self._manager_info_gen
        cached = self._all_manager_infos_cache
        if cached is not None:
            return cached
        loaded = tuple(await load_all_manager_route_infos())
        if gen == self._manager_info_gen:
            self._all_manager_infos_cache = loaded
            if self._manager_info_cache is None:
                self._manager_info_cache = {info.id: info for info in loaded}
            else:
                for info in loaded:
                    self._manager_info_cache[info.id] = info
        return loaded

    async def load_manager_infos(self, manager_ids: Sequence[str]) -> Mapping[str, ManagerRouteInfo]:
        if not manager_ids:
            return {}
        gen = self._manager_info_gen
        cache = self._manager_info_cache
        missing = [mid for mid in manager_ids if cache is None or mid not in cache]
        loaded: dict[str, ManagerRouteInfo] = {}
        if missing:
            loaded = dict(await load_manager_route_infos(missing))
            if gen == self._manager_info_gen:
                if self._manager_info_cache is None:
                    self._manager_info_cache = dict(loaded)
                else:
                    self._manager_info_cache.update(loaded)
        source = self._manager_info_cache if gen == self._manager_info_gen and self._manager_info_cache is not None else {
            **(cache or {}),
            **loaded,
        }
        return {mid: source[mid] for mid in manager_ids if mid in source}

    async def route_with_llm(self, candidates: Sequence[Any], message_text: str) -> str | None:
        from .. import chat_router_role, model_call

        root = self._runtime_root or getattr(self._bus, "runtime_root", None)
        if root is None:
            return None
        outcome = await chat_router_role.run(
            candidates,
            message_text,
            runtime_root=root,
            claude_bin=self._claude_bin,
        )
        if isinstance(outcome, model_call.CallOk):
            return outcome.value
        return None

    async def route_with_verdict(
        self,
        candidates: Sequence[Any],
        message_text: str,
        trigger_kind: Any,
    ) -> Any:
        from .. import chat_router_role, model_call

        root = self._runtime_root or getattr(self._bus, "runtime_root", None)
        if root is None:
            return None
        outcome = await chat_router_role.run_verdict(
            candidates,
            message_text,
            trigger_kind=trigger_kind,
            runtime_root=root,
            claude_bin=self._claude_bin,
        )
        if isinstance(outcome, model_call.CallOk):
            return outcome.value
        return None

    def resolve_chat(self, channel_id: str, chat_id: str) -> RouteDecision:
        return self._routing[channel_id].resolve(chat_id)

    async def register(self, adapter: ChannelAdapter) -> None:
        if parse_channel_id(adapter.channel_id) is not None:
            async with self.mutation_lock(adapter.channel_id):
                try:
                    snapshot = await load_snapshot(adapter.channel_id)
                except Exception:
                    logger.exception("%s not started: cannot load chat routing", adapter.channel_id)
                    raise
                self.bindings_changed(adapter.channel_id, snapshot)
                adapter._resolve_chat = self.resolve_chat
                adapter._manager_info_loader = self.load_manager_infos
                adapter._all_managers_loader = self.load_all_manager_infos
                adapter._routing_rules_loader = self.load_routing_rules
                adapter._routing_event_recorder = record_routing_event_safe
                adapter._router_runner = self.route_with_llm
                adapter._verdict_runner = self.route_with_verdict
        self._channels[adapter.channel_id] = adapter
        adapter.delivery_observer = lambda success: self.record_delivery(adapter.channel_id, success)
        adapter.outbound_gate = self.outbound_gate
        await adapter.start(self._bus)
        logger.info("channel %s (%s) registered", adapter.channel_id, adapter.channel_type)

    async def unregister(self, channel_id: str) -> None:
        adapter = self._channels.pop(channel_id, None)
        if adapter:
            await adapter.stop()
            logger.info("channel %s unregistered", channel_id)

    def prepare_stop_all(self) -> None:
        self._stopping = True
        for task in self._retries.values():
            task.cancel()
        for adapter in self._channels.values():
            adapter.prepare_stop()

    def cancel_outbound(self) -> None:
        """Cancel in-flight outbound loops. The caller marks sends that have already returned first."""
        for adapter in self._channels.values():
            task = getattr(adapter, "_outbound_task", None)
            if task is not None and not task.done():
                task.cancel()

    async def stop_all(self) -> None:
        self._stopping = True
        retries = list(self._retries.values())
        await cancel_tasks(retries)
        self._retries.clear()
        for channel_id in list(self._channels):
            await self.unregister(channel_id)

    def get(self, channel_id: str) -> ChannelAdapter | None:
        return self._channels.get(channel_id)

    @staticmethod
    def _not_running(channel_id: str) -> str:
        parsed = parse_channel_id(channel_id)
        if parsed is not None and parsed.builtin:
            return f"the {parsed.channel_type} channel is not running: enable it in Settings → Channels"
        return f"the bot {channel_id} is not running: enable it in Settings → Channels"

    async def notify(self, channel_id: str, chat: str, text: str, *,
                     idempotency_key: str | None = None, proactive: ProactiveRef | None = None,
                     group: bool = False) -> tuple[bool, str | None]:
        """Send through the running channel, retaining the event key across caller retries when supplied."""
        context_ref, context_group = turn_metrics.current_proactive()
        proactive = proactive or context_ref
        group = group or context_group
        record_key = (proactive.dedupe_key or idempotency_key or str(uuid4())) if proactive else idempotency_key
        adapter = self._channels.get(channel_id)
        if adapter is None:
            if proactive is not None:
                turn_metrics.record_proactive(proactive, channel_id=channel_id, chat=chat,
                                              group=group, external_id=None,
                                              outcome=PostOutcome.REJECTED.value, dedupe_key=record_key)
            return False, self._not_running(channel_id)
        await store_body(proactive, text, channel_id=channel_id, chat=chat,
                         group=group, dedupe_key=record_key or "")
        try:
            receipt = await adapter.notify(chat, text, **({"idempotency_key": idempotency_key}
                                                        if idempotency_key is not None else {}))
        except Exception:
            self.record_delivery(channel_id, False)
            if proactive is not None:
                turn_metrics.record_proactive(proactive, channel_id=channel_id, chat=chat, group=group,
                                              external_id=None, outcome=PostOutcome.UNKNOWN.value, dedupe_key=record_key)
            raise
        self.record_delivery(channel_id, receipt.success)
        if proactive is not None:
            turn_metrics.record_proactive(proactive, channel_id=channel_id, chat=chat,
                                          group=group,
                                          external_id=receipt.external_id, outcome=receipt.result.value, dedupe_key=record_key)
        return receipt.success, receipt.error

    async def notify_outcome(self, channel_id: str, chat: str, text: str, *,
                             idempotency_key: str | None = None, proactive: ProactiveRef | None = None,
                             group: bool = False) -> NotifyAnswer:
        """``notify`` for a schedule retry: the same send, plus whether it was refused or may have been accepted.

        A missing outcome, and a send of which any part already left, are unknown and are not asked again. Only a
        refusal before anything was sent is rejected. Every other caller keeps ``notify``'s ``(sent, error)`` pair.
        """
        context_ref, context_group = turn_metrics.current_proactive()
        proactive = proactive or context_ref
        group = group or context_group
        record_key = (proactive.dedupe_key or idempotency_key or str(uuid4())) if proactive else idempotency_key
        adapter = self._channels.get(channel_id)
        if adapter is None:
            if proactive is not None:
                turn_metrics.record_proactive(proactive, channel_id=channel_id, chat=chat,
                                              group=group, external_id=None,
                                              outcome=PostOutcome.REJECTED.value, dedupe_key=record_key)
            return notice_answer(False, self._not_running(channel_id), PostOutcome.REJECTED)
        await store_body(proactive, text, channel_id=channel_id, chat=chat,
                         group=group, dedupe_key=record_key or "")
        try:
            receipt = await adapter.notify(chat, text, **({"idempotency_key": idempotency_key}
                                                        if idempotency_key is not None else {}))
        except Exception:
            self.record_delivery(channel_id, False)
            if proactive is not None:
                turn_metrics.record_proactive(proactive, channel_id=channel_id, chat=chat, group=group,
                                              external_id=None, outcome=PostOutcome.UNKNOWN.value, dedupe_key=record_key)
            raise
        self.record_delivery(channel_id, receipt.success)
        if proactive is not None:
            turn_metrics.record_proactive(proactive, channel_id=channel_id, chat=chat,
                                          group=group,
                                          external_id=receipt.external_id, outcome=receipt.result.value, dedupe_key=record_key)
        sent_any = bool(receipt.external_id) and not receipt.success
        return notice_answer(receipt.success, receipt.error, receipt.outcome, sent_any=sent_any)

    async def post(self, channel_id: str, target: NotifyTarget, text: str, *,
                   reply_to: str | None = None, idempotency_key: str | None = None,
                   proactive: ProactiveRef | None = None) -> PostReceipt:
        """Post ``text`` to ``target`` through the running channel ``channel_id`` (``ChannelAdapter.post``)."""
        proactive = proactive or turn_metrics.current_proactive()[0]
        record_key = (proactive.dedupe_key or idempotency_key or str(uuid4())) if proactive else idempotency_key
        adapter = self._channels.get(channel_id)
        if adapter is None:
            if proactive is not None:
                turn_metrics.record_proactive(proactive, channel_id=channel_id, chat=target.id, group=target.group,
                                              external_id=None, outcome=PostOutcome.REJECTED.value,
                                              dedupe_key=record_key)
            return PostReceipt(False, error=self._not_running(channel_id), outcome=PostOutcome.REJECTED)
        original = text
        if target.group:
            text = for_group(text)
        await store_body(proactive, text, channel_id=channel_id, chat=target.id,
                         group=target.group, dedupe_key=record_key or "")
        try:
            receipt = await adapter.post(target, text, reply_to=reply_to, idempotency_key=idempotency_key)
        except Exception:
            self.record_delivery(channel_id, False)
            if proactive is not None:
                turn_metrics.record_proactive(proactive, channel_id=channel_id, chat=target.id, group=target.group,
                                              external_id=None, outcome=PostOutcome.UNKNOWN.value,
                                              dedupe_key=record_key)
            raise
        self.record_delivery(channel_id, receipt.success)
        if proactive is not None:
            turn_metrics.record_proactive(proactive, channel_id=channel_id, chat=target.id, group=target.group,
                                          external_id=receipt.external_ids[0] if receipt.external_ids else None,
                                          outcome=receipt.result.value, dedupe_key=record_key)
        return replace(receipt, replaced=True) if text != original else receipt

    async def post_card(self, channel_id: str, target: NotifyTarget, card: Any, *,
                        reply_to: str | None = None, idempotency_key: str | None = None,
                        proactive: ProactiveRef | None = None) -> PostReceipt:
        """Post ``card`` (``card_actions.Card``) to ``target`` like ``post`` (``ChannelAdapter.post_card``)."""
        proactive = proactive or turn_metrics.current_proactive()[0]
        record_key = (proactive.dedupe_key or idempotency_key or str(uuid4())) if proactive else idempotency_key
        adapter = self._channels.get(channel_id)
        if adapter is None:
            if proactive is not None:
                turn_metrics.record_proactive(proactive, channel_id=channel_id, chat=target.id, group=target.group,
                                              external_id=None, outcome=PostOutcome.REJECTED.value,
                                              dedupe_key=record_key)
            return PostReceipt(False, error=self._not_running(channel_id), outcome=PostOutcome.REJECTED)
        if target.group and (checked := for_group(card.text)) != card.text:
            card = replace(card, text=checked, buttons=())
        await store_body(proactive, card.text, channel_id=channel_id, chat=target.id,
                         group=target.group, dedupe_key=record_key or "")
        try:
            receipt = await adapter.post_card(target, card, reply_to=reply_to, idempotency_key=idempotency_key)
        except Exception:
            if proactive is not None:
                turn_metrics.record_proactive(proactive, channel_id=channel_id, chat=target.id, group=target.group,
                                              external_id=None, outcome=PostOutcome.UNKNOWN.value,
                                              dedupe_key=record_key)
            raise
        if proactive is not None:
            turn_metrics.record_proactive(proactive, channel_id=channel_id, chat=target.id, group=target.group,
                                          external_id=receipt.external_ids[0] if receipt.external_ids else None,
                                          outcome=receipt.result.value, dedupe_key=record_key)
        return receipt

    async def edit_card(self, channel_id: str, target: NotifyTarget, external_id: str, card: Any) -> PostReceipt:
        """Update a posted card through its adapter, preserving its format and the delivery result."""
        adapter = self._channels.get(channel_id)
        if adapter is None:
            return PostReceipt(False, error=self._not_running(channel_id), outcome=PostOutcome.REJECTED)
        if target.group and (checked := for_group(card.text)) != card.text:
            card = replace(card, text=checked, buttons=())
        return await adapter.edit_card(target, external_id, card)

    async def edit(self, channel_id: str, target: NotifyTarget, external_id: str, text: str) -> PostReceipt:
        """Edit one message through its running adapter, preserving the platform's delivery result."""
        adapter = self._channels.get(channel_id)
        if adapter is None:
            return PostReceipt(False, error=self._not_running(channel_id), outcome=PostOutcome.REJECTED)
        return await adapter.edit(target, external_id, text)

    async def send_file(
        self,
        channel_id: str,
        target: NotifyTarget,
        file_path: Path,
        *,
        filename: str,
        caption: str | None = None,
        idempotency_key: str | None = None,
    ) -> FileDeliveryResult:
        """Send a file through its running channel adapter."""
        adapter = self._channels.get(channel_id)
        if adapter is None:
            byte_size = await file_size_bytes(file_path)
            return FileDeliveryResult(
                status=FileDeliveryStatus.FAILED,
                filename=filename,
                byte_size=byte_size,
                channel_id=channel_id,
                error=self._not_running(channel_id),
                dedupe_key=idempotency_key or "",
            )
        return await adapter.send_file(
            target, file_path, filename=filename, caption=caption, idempotency_key=idempotency_key
        )

    async def read_quote(self, ref: QuoteRef, *, after: int) -> QuoteRead:
        """What a received message quotes, read by the running channel that received it (``QuoteReader``); raises
        ``QuoteUnavailable`` when that channel is not running or reads no quotes."""
        adapter = self._channels.get(ref.channel_id)
        if not isinstance(adapter, QuoteReader):
            raise QuoteUnavailable(f"{ref.channel_id} is not running" if adapter is None
                                   else f"{ref.channel_id} reads no quotes")
        return await adapter.read_quote(ref, after=after)

    def list_channels(self) -> list[dict[str, Any]]:
        return [
            {
                "channel_id": adapter.channel_id,
                "channel_type": adapter.channel_type,
                **adapter.healthcheck(),
            }
            for adapter in self._channels.values()
        ]
