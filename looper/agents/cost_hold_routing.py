"""Only exact operator replies decide spend holds; no model sees a hold command."""

from __future__ import annotations

import re

from ..db import cost_holds as store
from ..db.connection import get_pool
from . import cost_holds, gate_routing, operator_identity
from .cost_guard import BudgetScope
from .intent_routing import CROSS_CHAT_REPLY, RouteResult
from .message import is_lark

_CONTINUE = re.compile(r"继续(?: C-([1-9][0-9]{0,18})(?: ([0-9]+(?:\.[0-9]+)?))?)?")
_STOP = re.compile(r"停(?: C-([1-9][0-9]{0,18}))?")
_GROUP_HOLD = '未能处理花费等待。请在私聊或控制台查看详情。'


def _typed_chat(row):
    """The record's own chat, as typed columns. Mention is who to address, not which chat."""
    from .task_notice import NotifyTarget

    target = NotifyTarget.from_columns(row)
    channel = row.get('origin_channel_id')
    if target is None or not isinstance(channel, str) or not channel:
        return None
    return channel, target.kind, target.id, target.group


def _current_chat(envelope, group):
    from .task_notice import notify_target

    context = envelope.payload.get('channel_context') or {}
    chat = context.get('chat_id')
    sender = context.get('sender_id') or context.get('user_id')
    target = notify_target(envelope.source.agent_id, sender=str(sender) if sender else None,
                           chat=str(chat) if chat else None, group=group)
    channel = envelope.source.agent_id
    if target is None or not isinstance(channel, str) or not channel:
        return None
    return channel, target.kind, target.id, target.group


def _same_chat(record, current) -> bool:
    return record is not None and current is not None and record == current


def _one_task(row):
    ids = row.get('task_ids')
    if isinstance(ids, (list, tuple)) and len(ids) == 1 and isinstance(ids[0], str) and ids[0]:
        return ids[0]
    if row.get('scope') == BudgetScope.TASK and isinstance(row.get('scope_ref'), str) and row['scope_ref']:
        return row['scope_ref']
    return None


async def hold_chat_owner(conn, row):
    """The one chat this hold belongs to, read on ``conn``. A global-day or role-day hold has none.

    A hold with one related task is not thereby owned by that task's chat when its scope is the whole day
    or one role. The deciding transaction uses this, not a snapshot taken earlier.
    """
    if row.get('scope') not in (BudgetScope.TASK, BudgetScope.SCHEDULE_DAY):
        return None
    found = _typed_chat(row)
    if found is not None:
        return found
    task_id = _one_task(row)
    if task_id is None:
        return None
    task = await (conn or get_pool()).fetchrow(
        'SELECT origin_channel_id, chat_id, chat_kind, chat_mention, chat_group FROM tasks WHERE id=$1', task_id)
    return None if task is None else _typed_chat(task)


async def route(envelope, *, platform):
    if not cost_holds.needs_service():
        return None
    text = " ".join(str(envelope.payload.get('text') or '').split())
    continuing = _CONTINUE.fullmatch(text)
    match = continuing or _STOP.fullmatch(text)
    if match is None:
        return None
    channel = envelope.source.channel or ''
    context = envelope.payload.get('channel_context') or {}
    group = gate_routing._group(channel, context) if is_lark(channel) or channel == 'telegram' else False
    sender = context.get('sender_id') or context.get('user_id')
    client = context.get('client') or {}
    operator = await operator_identity.operator_sender_id(envelope.source.agent_id) if channel != 'web' else None
    sender_text = str(sender) if sender else None
    if group:
        allowed = operator_identity.may_act_in_bound_group(
            bound=envelope.explicitly_bound_chat, sender=sender_text, operator_id=operator,
            principal_kind=context.get('sender_kind'))
    else:
        allowed = operator_identity.is_operator(channel=channel, group=group, sender=sender_text,
                client_id=client.get('id'), operator_id=operator)
    explicit = match.group(1)
    bound_chat = _current_chat(envelope, True) if group else None
    if not allowed or (group and bound_chat is None):
        return RouteResult(CROSS_CHAT_REPLY) if group and explicit and envelope.explicitly_bound_chat else None
    if explicit:
        number = int(explicit)
        if number > 9223372036854775807:
            return RouteResult(CROSS_CHAT_REPLY if group else '没有这条花费等待。')
        # In private chat a bare 「继续 C-<id>」 decides any pending hold (spend or unanswered).
        row = None
        if group or (continuing and continuing.group(2) is None):
            row = await store.get(number)
        if not group and continuing and continuing.group(2) is None:
            if row is None or row.get('state') != 'pending':
                return None
        if group:
            if (row is None or row.get('state') != 'pending'
                    or not _same_chat(await hold_chat_owner(None, row), bound_chat)):
                return RouteResult(CROSS_CHAT_REPLY)
    else:
        pending = await store.list_pending()
        if not pending and not group:
            return None
        if group:
            pending = [row for row in pending if _same_chat(await hold_chat_owner(None, row), bound_chat)]
            if not pending:
                return RouteResult(CROSS_CHAT_REPLY)
        if len(pending) != 1:
            return RouteResult('有多条花费等待，请回复「继续 C-<id> <新上限美元>」或「停 C-<id>」。')
        number = pending[0]['id']
    amount = float(continuing.group(2)) if continuing and continuing.group(2) else None
    via = 'dashboard' if channel == 'web' else 'lark' if is_lark(channel) else 'telegram'

    async def execute():
        try:
            decided = await cost_holds.decide(number, 'continue' if continuing else 'stop', amount, via=via,
                                              platform=platform, bound_chat=bound_chat,
                                              allow_auto_limit=bound_chat is None)
        except cost_holds.GroupHoldUnavailable:
            return CROSS_CHAT_REPLY
        except ValueError as exc:
            return _GROUP_HOLD if group else str(exc)
        if not continuing:
            return f'C-{number} 已停下。'
        applied = decided.get('applied_limit_usd') if isinstance(decided, dict) else None
        if applied is not None:
            if amount is None:
                return f'C-{number} 已继续，上限已自动提高至 ${applied:g}。'
            return f'C-{number} 已继续，上限已提高至 ${applied:g}。'
        return f'C-{number} 已继续。'

    return RouteResult(action=execute)


async def before_intent(manager, envelope):
    """Keep both exact-reply routers inside the Manager's existing cancellable preparation step."""
    if cost_holds.needs_service() and manager.ops is not None:
        result = await route(envelope, platform=manager.ops.platform)
        if result is not None:
            return result
    return await manager._route_intent(envelope)
