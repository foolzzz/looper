"""One operator alert per durable account-freeze event."""

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
import logging
from enum import StrEnum

from ..db import profile_registry, provider_limits, system_settings

logger = logging.getLogger(__name__)
Sender = Callable[..., Awaitable[tuple[bool, str | None]]]
_sender: Sender | None = None


def configure(sender: Sender | None) -> None:
    global _sender
    _sender = sender


async def freeze_alert(
    provider_id: str,
    event_id: int,
    *,
    until: datetime | None,
    until_known: bool,
    waiting: int,
) -> None:
    """Deduplicate successful sends; release unsuccessful claims for retry."""
    from .gate_service import dashboard_target

    key = f"admission_alert_sent:{event_id}"
    claimed = sent = False
    try:
        sender = _sender
        chat = await dashboard_target()
        if sender is None or chat is None:
            return
        claimed = await system_settings.claim(key, "sent")
        if not claimed:
            return
        account = await profile_registry.get_provider(provider_id)
        windows = await provider_limits.windows(provider_id)
        names = (
            ", ".join(w["window_name"] for w in windows if w["status"] == "rejected")
            or "unknown window"
        )
        reset = (
            (until - timedelta(seconds=60)).astimezone().strftime("%Y-%m-%d %H:%M %Z")
            if until_known and until
            else "重置时间未知"
        )
        text = f"账号 {account['name'] if account else provider_id} 的额度已用完（{names}），{reset}；{waiting} 个运行等待继续。"
        logger.warning("admission freeze: %s", text)
        sent, error = await sender(
            chat.channel_id,
            chat.target.id,
            text,
            group=chat.target.group,
            idempotency_key=f"admission-freeze:{event_id}",
        )
        if not sent:
            logger.error("cannot send admission freeze alert: %s", error)
    except Exception:
        logger.error("cannot deliver admission freeze alert", exc_info=True)
    finally:
        if claimed and not sent:
            try:
                await system_settings.put_settings({key: None})
            except Exception:
                logger.error("cannot release admission freeze alert claim", exc_info=True)


async def pause_alert(
    provider_id: str,
    *,
    paused: bool,
    window: str | None,
    utilization: float,
    resets_at: datetime | None,
    started: datetime,
    deferred: int,
    waiting: int,
) -> bool:
    """One alert as an account's background lane pauses and one as it resumes, keyed by the pause's window and
    reset (its start day when the reset is unknown), so a restart during the pause sends neither again. A second
    pause of the same window before the same reset (utilization dipping under the threshold and back) has the same
    keys and is not announced again: the first alert already named that reset."""
    account = await profile_registry.get_provider(provider_id)
    name = account["name"] if account else provider_id
    label = window or "unknown window"
    episode = resets_at.isoformat() if resets_at else f"day-{started.astimezone().date().isoformat()}"
    reset = resets_at.astimezone().strftime("%Y-%m-%d %H:%M %Z") if resets_at else "重置时间未知"
    if paused:
        text = (f"账号 {name} 的 {label} 窗口已用 {utilization:.0%}，后台车道暂停：定时任务和后台运行先不启动，"
                f"{reset} 重置后继续；当前 {deferred} 个定时运行延后，{waiting} 个后台运行等待。")
    else:
        text = f"账号 {name} 的后台车道已恢复（{label} 窗口）；暂停期间 {deferred} 个定时运行延后，现在按计划启动。"
    logger.warning("admission background %s: %s", "pause" if paused else "resume", text)
    kind = "admission_pause" if paused else "admission_resume"
    return await operator_notice(f"{kind}:{provider_id}:{label}:{episode}", text)


class NoticeReceipt(StrEnum):
    CONFIRMED = "confirmed"
    PREVIOUSLY_CONFIRMED = "previously_confirmed"
    NOT_SENT = "not_sent"


async def operator_notice(key: str, text: str) -> bool:
    """Whether this call sent the operator notice."""
    return await operator_notice_receipt(key, text) is NoticeReceipt.CONFIRMED


async def operator_notice_receipt(key: str, text: str) -> NoticeReceipt:
    """Send once per key, with an atomic claim distinct from a confirmed receipt."""
    from .gate_service import dashboard_target

    claimed = sent = False
    try:
        if not (claimed := await system_settings.claim_missing(key, "sending")):
            stored = (await system_settings.get_settings([key])).get(key)
            return (NoticeReceipt.PREVIOUSLY_CONFIRMED if stored == "sent" else NoticeReceipt.NOT_SENT)
        chat = await dashboard_target()
        sender = _sender
        if sender is None or chat is None:
            return NoticeReceipt.NOT_SENT
        sent, error = await sender(chat.channel_id, chat.target.id, text, group=chat.target.group,
                                   idempotency_key=key)
        if sent:
            await system_settings.put_settings({key: "sent"})
        else:
            logger.error("cannot send operator notice %s: %s", key, error)
    except Exception:
        logger.error("cannot deliver operator notice %s", key, exc_info=True)
    finally:
        if claimed and not sent:
            try:
                await system_settings.put_settings({key: None})
            except Exception:
                logger.error("cannot release operator notice claim %s", key, exc_info=True)
    return NoticeReceipt.CONFIRMED if sent else NoticeReceipt.NOT_SENT
