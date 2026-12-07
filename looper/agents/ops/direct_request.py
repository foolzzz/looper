"""Whether a create may also start, from typed fields on the turn. No text matching.

The setting is off unless the operator turns it on. While it is off, ``start`` is not an argument of
``looper_task_create`` and a confirmation does not name a start. While it is on, every condition below has to hold
or the task stays ready and the start is asked about, the same way a start that is not allowed already is.

- The sender is the operator, and the conversation is a private chat (Lark private, Telegram private, or a web
  session authenticated as the operator). A group chat never qualifies. Another sender, including an API client,
  does not.
- The request is this message's own body: not a forward, not a quoted reply, not an attachment, not a link card,
  and not a tool result. A URL the operator typed in the body is their text. Only a typed link or tool-result
  field holds the start. Words such as "please start it directly" are never read.
- On the web, ``POST /api/v1/operator_chat/send`` copies an optional ``composition`` onto
  ``channel_context``. The dashboard page does not send it yet. The shape is::

      {"source": "input", "pasted": false,
       "parts": [{"kind": "typed", "text": "..."}]}

  ``parts`` may also be ``paste``, ``attachment``, ``quote``, ``forward``, ``link`` or ``tool_result``. A missing
  composition, ``pasted`` true, an empty or unknown part list, or any part that is not ``typed``, does not start.
  Lark and Telegram have no paste marker; a plain body there counts as the operator's own writing.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .. import chat_settings
from . import Call

# Context keys a channel sets for a reply or a thread. Same set as a ledger command refuses to treat as typed.
_QUOTED_KEYS = ("quote", "external_reply", "reply_to_message_id", "reply_to", "root_id", "thread_id")
# A web composition part that is not the operator's own typing. Unknown kinds fail closed (``UNMARKED``).
_PART_HELD = {
    "paste": "pasted",
    "attachment": "attachment",
    "quote": "quoted",
    "forward": "forwarded",
    "link": "link",
    "tool_result": "tool_result",
}


def _payload(turn: Any) -> Mapping[str, Any]:
    envelope = getattr(turn, "envelope", None)
    payload = getattr(envelope, "payload", None)
    return payload if isinstance(payload, Mapping) else {}


def _context(turn: Any) -> Mapping[str, Any]:
    context = _payload(turn).get("channel_context")
    return context if isinstance(context, Mapping) else {}


def _filled(value: Any) -> bool:
    """A typed field the channel set: true, a non-empty string, or a non-empty list or object. Never a substring."""
    if value is True:
        return True
    if isinstance(value, str):
        return bool(value)
    if isinstance(value, (list, tuple, Mapping)):
        return bool(value)
    return False


def _quote(payload: Mapping[str, Any], context: Mapping[str, Any]) -> tuple[str, str] | None:
    """A forward or a quoted reply on the envelope, or None. A present ``quote_ref`` that is not a forward fails
    closed, including a value that is not an object."""
    from .tasks import StartHeld

    quote = payload.get("quote_ref")
    if "quote_ref" in payload and quote not in (None, ""):
        kind = quote.get("kind") if isinstance(quote, Mapping) else None
        if kind == "forward":
            return StartHeld.FORWARDED, ""
        return StartHeld.QUOTED, ""
    if context.get("forward_origin") is True or context.get("content_kind") == "forward":
        return StartHeld.FORWARDED, ""
    if any(_filled(context.get(key)) for key in _QUOTED_KEYS):
        return StartHeld.QUOTED, ""
    return None


def _card(payload: Mapping[str, Any], context: Mapping[str, Any]) -> tuple[str, str] | None:
    """A typed link card or tool result. A URL string in the body is not a card and is not looked at."""
    from .tasks import StartHeld

    link = payload.get("link") if isinstance(payload.get("link"), Mapping) else context.get("link")
    if isinstance(link, Mapping) and link:
        return StartHeld.LINK, ""
    tool = payload.get("tool_result", context.get("tool_result"))
    if tool is True or (isinstance(tool, Mapping) and tool):
        return StartHeld.TOOL_RESULT, ""
    return None


def _parts(parts: Any) -> tuple[str, str] | None:
    """The first web part that is not the operator's typing, or None when every part is ``typed``. ``UNMARKED``
    when ``parts`` is present but not a list of typed objects (fail closed)."""
    from .tasks import StartHeld

    if parts is None:
        return None
    if not isinstance(parts, list) or not parts:
        return StartHeld.UNMARKED, ""
    for part in parts:
        if not isinstance(part, Mapping):
            return StartHeld.UNMARKED, ""
        kind = part.get("kind")
        if kind == "typed":
            continue
        reason = _PART_HELD.get(kind)
        if reason is None:
            return StartHeld.UNMARKED, ""
        return StartHeld(reason), ""
    return None


def _web(context: Mapping[str, Any]) -> tuple[str, str] | None:
    """Why a web message does not start, or None when its composition says the operator typed it."""
    from .tasks import StartHeld

    composition = context.get("composition")
    if not isinstance(composition, Mapping):
        return StartHeld.UNMARKED, ""
    if composition.get("pasted") is True:
        return StartHeld.PASTED, ""
    held = _parts(composition.get("parts"))
    if held is not None:
        return held
    if composition.get("source") != "input" or composition.get("pasted") is not False:
        return StartHeld.UNMARKED, ""
    return None


def _shape(turn: Any) -> tuple[str, str] | None:
    """A hold ``(reason, detail)`` from typed fields, or None when the message's own body may start a task."""
    from .tasks import StartHeld

    if turn.group:
        return StartHeld.NOT_PRIVATE, ""
    if turn.client_id is not None:
        return StartHeld.OTHER_SENDER, ""
    payload, context = _payload(turn), _context(turn)
    attachments = payload.get("attachments")
    if isinstance(attachments, list) and attachments:
        return StartHeld.ATTACHMENT, ""
    quoted = _quote(payload, context)
    if quoted is not None:
        return quoted
    card = _card(payload, context)
    if card is not None:
        return card
    if turn.channel == "web":
        return _web(context)
    return None


async def hold(call: Call) -> tuple[str, str] | None:
    """Why create-and-start leaves this call ready, or None when the typed shape allows a start.

    While the setting is off this returns None. Callers still do not start: ``start`` is not in the tool schema,
    and ``asked`` is false, so ``_start_created`` is not entered."""
    if not chat_settings.create_and_start_enabled():
        return None
    return _shape(call.turn)


async def start_named(call: Call) -> bool:
    """Whether a new-project confirmation may name the start. Off, it may not. On, not for outside content and not
    for a message that is not an authored private body."""
    if not chat_settings.create_and_start_enabled():
        return False
    if call.untrusted:
        return False
    return await hold(call) is None
