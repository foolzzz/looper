"""Operator-owned spend decisions, notifications and task wakeups; never model context."""

from __future__ import annotations

import logging
import math
from enum import Enum

from ..db import cost_holds as store, tasks as db_tasks
from ..db.connection import get_pool
from .completion_events import WEB_CHANNEL_ID
from .message import AgentAddress, MessageEnvelope, MessageType, TASK_ROUTER_ADDRESS, planner_address

logger = logging.getLogger(__name__)


class HoldScope(str, Enum):
    """Where a hold applies. ``schedule`` is the schedule as a whole, not its day.

    The first four values match ``BudgetScope``. Admission never uses ``schedule``.
    """

    TASK = "task"
    SCHEDULE_DAY = "schedule_day"
    ROLE_DAY = "role_day"
    GLOBAL_DAY = "global_day"
    SCHEDULE = "schedule"
_platform = None
_sender = None
_poster = None
_dashboard_url = ''


def needs_service():
    """Keep existing decisions reachable after enforcement is switched off."""
    from . import cost_guard, cost_guard_settings

    config = cost_guard_settings.cached()
    return (cost_guard.current().holds_need_recovery
            or config.mode is cost_guard_settings.Mode.ENFORCE
            or config.unanswered.enabled)


async def initialize(*, pool=None):
    """Note holds that still need a task wakeup.

    Unsent questions are not delivered here. ``serve`` calls this before any channel
    adapter exists, then sends those questions after every adapter is registered and the
    outbound gate is open. A later unanswered pass retries a send that still failed.
    """
    from . import cost_guard

    pool = pool or get_pool()
    cost_guard.current().holds_need_recovery = await pool.fetchval(
        "SELECT EXISTS (SELECT 1 FROM cost_holds WHERE state='pending' OR applied_at IS NULL)")


async def resume_unanswered_questions(*, pool=None):
    """Send questions that were stored but never delivered. A timeout leaves ``asked_at`` null, so a restart retries."""
    from .gate_service import task_dashboard_chat

    pool = pool or get_pool()
    rows = await pool.fetch(
        "SELECT h.*, s.name AS schedule_name FROM cost_holds h "
        "LEFT JOIN schedules s ON h.scope = 'schedule' AND s.id = h.scope_ref "
        "WHERE h.state = 'pending' AND h.asked_at IS NULL AND (h.reason = 'unanswered' OR h.scope = 'task') "
        "ORDER BY h.id")
    for row in rows:
        try:
            if row['reason'] == 'unanswered':
                await _unanswered_question(dict(row), pool=pool)
            elif await task_dashboard_chat(row['scope_ref'], pool=pool):
                await _question(dict(row), pool=pool)
        except Exception:
            logger.exception('cannot resume unanswered question %s', row['id'])


def configure(platform=None, *, sender=None, poster=None, dashboard_url=''):
    global _platform, _sender, _poster, _dashboard_url
    _platform, _sender, _poster, _dashboard_url = platform, sender, poster, dashboard_url


async def deliver_unsent_questions(platform=None, *, sender=None, poster=None, dashboard_url='', pool=None):
    """Install the sender, then send questions a restart left with ``asked_at`` null.

    A send that times out or finds the channel not running leaves ``asked_at`` null,
    so a later pass retries it.
    """
    configure(platform, sender=sender, poster=poster, dashboard_url=dashboard_url)
    await resume_unanswered_questions(pool=pool)


def _value(value):
    return value.value if hasattr(value, 'value') else value


async def create_hold(scope, ref, currency=None, limit=None, spent=None, reason='budget', *, task_id=None,
                      estimate_usd=0, pushes=None, platform=None, pool=None):
    from . import cost_guard

    if reason == 'unanswered':
        currency = limit = spent = None
    task_id = task_id or (ref if _value(scope) == 'task' else None)
    row, created = await store.create_hold(_value(scope), ref, _value(currency), limit, spent, reason,
                                            task_id=task_id, estimate_usd=estimate_usd, pushes=pushes, pool=pool)
    # Keep recovery enabled until restart: clearing a cached flag on a tick can race a new hold commit.
    cost_guard.current().holds_need_recovery = True
    runtime = platform or _platform
    if runtime is not None and task_id:
        task = getattr(getattr(runtime, 'task_router', None), '_tasks', {}).get(task_id)
        if task is not None:
            task.status = 'awaiting_budget'
    if created:
        from . import mobile_push
        mobile_push.schedule_notify(
            "cost_hold",
            str(row["id"]),
            title="花费达到上限",
            body=f"{row['scope']} · {row['scope_ref']}",
        )
        try:
            await _question(row, pool=pool)
        except Exception:
            # A notification failure never releases the waiting task; the dashboard still holds its decision.
            logger.exception('cannot notify spend hold %s', row['id'])
    return row, created


async def _schedule_name(row) -> str:
    from .attention import _plain

    name = row.get('schedule_name')
    if not name:
        name = await get_pool().fetchval("SELECT name FROM schedules WHERE id=$1", row['scope_ref'])
    return _plain(name or row['scope_ref'])


async def _send_hold(row, text, *, urgency, dedupe_key, source_ref=None, proactive_dedupe=None, pool=None) -> bool:
    from . import chat_settings, proactive_delivery as delivery
    from .gate_service import dashboard_target, main_dashboard_chat, task_dashboard_chat
    from .turn_metrics import ProactiveSource, proactive_send

    if _sender is None:
        return False
    dashboard_thread = await task_dashboard_chat(row['scope_ref'], pool=pool) if row['scope'] == 'task' else None
    target = dashboard_thread or await dashboard_target()
    if target is None and row['scope'] != 'task':
        target = await main_dashboard_chat(pool=pool)
    if target is None:
        return False
    if chat_settings.delivery_enabled():
        decision = await delivery.decide(delivery.Delivery(delivery.DeliveryKind.ADVISOR_ALERT, urgency,
            delivery.ChatKind.GROUP if target.target.group else delivery.ChatKind.DIRECT),
            dedupe_key=dedupe_key, channel_id=target.channel_id, chat=target.target.id,
            last_user_message_at=None, source_ref=source_ref,
            task_id=row['scope_ref'] if row['scope'] == 'task' else None)
        if decision.outcome is not delivery.Outcome.SEND:
            return False
    with proactive_send(ProactiveSource.ADVISOR_ALERT,
                        row['scope_ref'] if row['scope'] == 'task' else None, dedupe_key=proactive_dedupe):
        if target.channel_id == WEB_CHANNEL_ID:
            receipt = await _poster(target.channel_id, target.target, text, idempotency_key=dedupe_key)
            sent, error = receipt.success, receipt.error
        else:
            sent, error = await _sender(target.channel_id, target.target.id, text, idempotency_key=dedupe_key,
                                       group=target.target.group)
    if not sent:
        logger.warning('cannot send spend hold %s: %s', dedupe_key, error)
    elif dashboard_thread is not None:
        await (pool or get_pool()).execute(
            "UPDATE cost_holds SET asked_at = COALESCE(asked_at, now()) WHERE id = $1", row['id'])
    return bool(sent)


async def _question(row, *, pool=None):
    from . import proactive_delivery as delivery

    if row.get('reason') == 'unanswered':
        await _unanswered_question(row, pool=pool)
        return
    label = f"C-{row['id']}"
    scope = '任务' if row['scope'] == 'task' else '今天的全局花费'
    currency = '等价花费' if row['currency'] == 'equivalent_usd' else '真钱'
    link = _dashboard_url.rstrip('/') + '/#work/manager'
    opening = ("对外审查今天的预算用完了，要提高上限吗？被拦下的动作不会自动重发。"
               if row['reason'] == 'review_budget' else f"{scope}的{currency}到了上限，")
    expiry = '24 小时未答复将停下。' if row['task_ids'] else '24 小时未回答，上限不变。'
    text = (f"{label}：{opening}已花及预留 ${row['spent_usd']:g} / 上限 ${row['limit_usd']:g}。\n"
            f"回复「继续 {label} <新上限美元>」或「停 {label}」；只有一条等待时也可回复「继续」或「停」。\n"
            f"{expiry}控制台：{link}")
    logger.warning('spend hold %s waits for the operator', label)
    await _send_hold(row, text, urgency=delivery.Urgency.BLOCKING, dedupe_key=f"cost-hold:{row['id']}",
                     source_ref=label, pool=pool)


async def _unanswered_question(row, *, pool=None):
    from . import cost_guard_settings, proactive_delivery as delivery

    rule = cost_guard_settings.cached().unanswered
    name = await _schedule_name(row)
    label = f"C-{row['id']}"
    link = _dashboard_url.rstrip('/') + '/#work/manager'
    text = (f"{label}：『{name}』{rule.window_days} 天推了 {row['pushes']} 条，你都没回。"
            f"还要继续推吗？回复「继续 {label}」（{rule.snooze_days} 天内不再问）或「停 {label}」（暂停这个定时任务）。"
            f"{rule.pause_after_days} 天内不回答、也没回过它的推送，会自动暂停。控制台：{link}")
    logger.warning('unanswered pushes %s wait for the operator', label)
    if await _send_hold(row, text, urgency=delivery.Urgency.BLOCKING, dedupe_key=f"cost-hold:{row['id']}",
                        source_ref=label):
        await (pool or get_pool()).execute(
            "UPDATE cost_holds SET asked_at = COALESCE(asked_at, now()) WHERE id = $1", row['id'])


async def _paused_notice(hold_id, name, pause_days):
    """One normal-urgency notice after the pause has committed. The dedupe key is the hold."""
    from . import attention, proactive_delivery as delivery

    plain = attention._plain(name)
    text = (f"『{plain}』已自动暂停：{pause_days} 天没有回答，也没回过它的推送。"
            "在控制台的「需要你处理」里点「恢复」，或让管家恢复它。")
    key = f"unanswered-pause:{hold_id}"
    logger.warning('schedule paused for unanswered pushes %s', hold_id)
    await _send_hold({'id': hold_id, 'scope': 'schedule', 'scope_ref': None}, text,
                     urgency=delivery.Urgency.NORMAL, dedupe_key=key, source_ref=plain, proactive_dedupe=key)


async def _continue_limit(conn, row, new_limit, *, allow_auto_limit=False):
    """Validate and change the cap under the same transaction that decides the hold."""
    from . import cost_guard

    if new_limit is not None and (isinstance(new_limit, bool) or not isinstance(new_limit, (float, int))
                                 or not math.isfinite(new_limit) or new_limit < 0):
        raise ValueError('新的上限必须是非负有限美元金额。')
    if row['scope'] == 'task':
        current = await conn.fetchval("SELECT COALESCE(t.budget_usd,p.task_budget_usd) FROM tasks t "
            "JOIN projects p ON p.id=t.project_id WHERE t.id=$1 FOR UPDATE OF t", row['scope_ref'])
    elif row['scope'] in ('global_day', 'role_day'):
        cap = 'daily_equivalent_usd' if row['currency'] == 'equivalent_usd' else 'daily_usd'
        key = (f"cost_guard.roles.{row['scope_ref']}.{cap}" if row['scope'] == 'role_day'
               else f'cost_guard.{cap}')
        raw = await conn.fetchval("SELECT value FROM system_settings WHERE key=$1", key)
        current = float(raw) if raw is not None else None
    else:
        raise ValueError('此类花费等待暂不能继续。')
    spent = float(row['spent_usd'] or 0.0)
    guard = cost_guard.current()
    # Midnight changes a global hold's applicable spend. Refresh uses the scheduler's own day boundary.
    if guard.config.mode.value == 'enforce' and guard.day is not None:
        for counter in guard.snapshot()['counters']:
            if (counter['scope'], counter['scope_ref'], counter['currency']) == (
                    row['scope'], row['scope_ref'], row['currency']):
                spent = counter['spent_usd'] + counter['reserved_usd']
                break
    projected = spent + float(row['launch_estimate_usd'] or 0.0)
    if new_limit is None:
        if current is not None and (current <= spent or current < projected):
            if not allow_auto_limit:
                raise ValueError(f"请回复「继续 C-{row['id']} <新上限美元>」，给出能覆盖 ${projected:g} 的上限金额。")
            step = max(float(row['limit_usd'] or 0.0), 5.0)
            new_limit = round(max(float(current), spent, projected) + step, 2)
        else:
            return None
    if new_limit <= spent or new_limit < projected or (current is not None and new_limit <= current):
        raise ValueError(f'新的上限必须高于当前上限，并覆盖已花、预留和本次预估金额（${projected:g}）。')
    if row['scope'] == 'task':
        await conn.execute('UPDATE tasks SET budget_usd=$2 WHERE id=$1', row['scope_ref'], new_limit)
    else:
        await conn.execute("INSERT INTO system_settings(key,value) VALUES ($1,$2) ON CONFLICT(key) "
                           "DO UPDATE SET value=EXCLUDED.value,updated_at=now()", key, repr(float(new_limit)))
    return float(new_limit)


class GroupHoldUnavailable(ValueError):
    """The group is not authorized to decide or see the spend hold."""


async def decide(hold_id, decision, new_limit_usd=None, *, via, platform=None, pool=None, bound_chat=None,
                 allow_auto_limit: bool = False):
    if decision not in ('continue', 'stop') or via not in ('dashboard', 'api', 'lark', 'telegram'):
        raise ValueError('无效的花费决定或来源。')
    if decision == 'stop' and new_limit_usd is not None:
        raise ValueError('停下时不应指定新上限。')
    if decision == 'continue':
        from . import cost_guard
        await cost_guard.refresh_day()
    pool = pool or get_pool()
    applied_limit = None
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow('SELECT * FROM cost_holds WHERE id=$1 FOR UPDATE', hold_id)
        if bound_chat is not None:
            from .cost_hold_routing import hold_chat_owner

            if row is None or row['state'] != 'pending' or await hold_chat_owner(conn, row) != bound_chat:
                raise GroupHoldUnavailable
            if row['reason'] != 'unanswered' and decision == 'continue' and new_limit_usd is None:
                raise ValueError('A group budget continuation requires a new limit.')
        if row is None:
            raise ValueError(f'没有 C-{hold_id} 这条花费等待。')
        if row['state'] != 'pending':
            raise ValueError(f'C-{hold_id} 已处理。')
        if row['reason'] == 'unanswered':
            if decision == 'continue' and new_limit_usd is not None:
                raise ValueError('这条提问不需要上限')
            from . import cost_guard_settings

            if decision == 'continue':
                await conn.execute(
                    "UPDATE schedules SET unanswered_snooze_until = now() + make_interval(days => $2) WHERE id = $1",
                    row['scope_ref'], cost_guard_settings.cached().unanswered.snooze_days)
            else:
                await conn.execute(
                    "UPDATE schedules SET enabled = false, pause_reason = 'operator', paused_at = now(), "
                    "next_fire_at = NULL WHERE id = $1", row['scope_ref'])
            row = dict(await conn.fetchrow(
                "UPDATE cost_holds SET state=$2, decided_at=now(), decided_via=$3, applied_at=now() "
                "WHERE id=$1 RETURNING *", hold_id, 'continued' if decision == 'continue' else 'stopped', via))
        else:
            if decision == 'continue':
                applied_limit = await _continue_limit(
                    conn, row, new_limit_usd,
                    allow_auto_limit=bool(allow_auto_limit) and bound_chat is None,
                )
            row = dict(await conn.fetchrow("UPDATE cost_holds SET state=$2,decided_at=now(),decided_via=$3 "
                "WHERE id=$1 RETURNING *", hold_id, 'continued' if decision == 'continue' else 'stopped', via))
    if applied_limit is not None:
        row['applied_limit_usd'] = applied_limit
    if decision == 'continue':
        from . import cost_guard
        if cost_guard.current().config.mode.value == 'enforce':
            await cost_guard.refresh()
    await _apply(row, decision, platform or _platform, pool)
    from . import mobile_push
    mobile_push.schedule_dismiss(str(row["id"]), event_kind="cost_hold")
    return row


async def _wake(row, decision, platform, db):
    if platform is None or platform.bus is None:
        return False
    for task_id in row['task_ids']:
        persisted = await db_tasks.get_task(task_id, pool=db)
        if persisted is None or persisted['status'] not in db_tasks.ACTIVE_STATUSES:
            continue
        if decision == 'continue' and persisted['status'] == 'awaiting_budget':
            continue
        task = getattr(getattr(platform, 'task_router', None), '_tasks', {}).get(task_id)
        if task is not None and decision == 'continue':
            task.status = 'running'
        await platform.bus.publish(MessageEnvelope.create(source=AgentAddress('system', 'cost-holds'),
            target=planner_address(task_id) if decision == 'continue' else TASK_ROUTER_ADDRESS,
            message_type=MessageType.SYSTEM_EVENT if decision == 'continue' else MessageType.TASK_STOP,
            payload={'type': 'cost_hold_continue', 'task_id': task_id} if decision == 'continue' else
                    {'task_id': task_id, 'stop_note': 'stopped at a spend hold'}))
    return True


async def _apply(row, decision, platform, pool):
    try:
        if decision == 'continue':
            # Commit the status before a fast consumer can read the wakeup.
            await pool.execute("UPDATE tasks SET status='running' WHERE id=ANY($1::text[]) "
                "AND status='awaiting_budget' AND NOT EXISTS "
                "(SELECT 1 FROM cost_holds h WHERE h.state='pending' AND tasks.id=ANY(h.task_ids)) AND EXISTS "
                "(SELECT 1 FROM cost_holds WHERE id=$2 AND applied_at IS NULL)", row['task_ids'], row['id'])
        async with pool.acquire() as conn, conn.transaction():
            pending = await conn.fetchrow('SELECT * FROM cost_holds WHERE id=$1 AND applied_at IS NULL FOR UPDATE',
                                          row['id'])
            if pending is not None:
                if await _wake(dict(pending), decision, platform, conn):
                    await conn.execute('UPDATE cost_holds SET applied_at=now() WHERE id=$1', row['id'])
    except Exception:
        # The state and the work to wake survive a disconnected bus or a crash before acknowledgement.
        logger.exception('spend hold %s has a pending task wakeup', row['id'])


async def expire(*, platform=None, pool=None):
    pool = pool or get_pool()
    rows = await pool.fetch("UPDATE cost_holds SET state='expired',decided_at=now() "
                            "WHERE state='pending' AND reason <> 'unanswered' "
                            "AND created_at <= now()-interval '24 hours' RETURNING *")
    pending = await pool.fetch("SELECT * FROM cost_holds WHERE state <> 'pending' AND applied_at IS NULL "
                               "ORDER BY decided_at,id")
    for row in pending:
        await _apply(dict(row), 'continue' if row['state'] == 'continued' else 'stop', platform or _platform, pool)
    return [dict(row) for row in rows]
