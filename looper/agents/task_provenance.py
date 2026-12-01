"""Where a write that puts content into a task or a schedule came from, and the one place that marks it.

Every write a model asks for runs inside ``write`` with the ``Provenance`` of its call: the kinds of content from
elsewhere (``db.tasks.UntrustedInput``) its turn and session read. A write whose reads nobody computed (None) is
marked ``unknown``, never taken as clean. The operator's own actions outside a Manager turn are ``DIRECT``.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from typing import Any, TypeVar

from ..db import tasks as db_tasks
from ..db.tasks import UntrustedInput


class Direct(Enum):
    """The operator's own action (dashboard, ``/api/v1``, a command-line or API client): trusted as it is."""

    OPERATOR = "operator"


DIRECT = Direct.OPERATOR


@dataclass(frozen=True)
class Read:
    """The computed reads behind a write a model asked for; none read is ``Read()``."""

    sources: tuple[str, ...] = ()


Provenance = Read | Direct | None  # None: not computed

logger = logging.getLogger(__name__)
_writing: ContextVar[bool] = ContextVar("task_provenance_writing", default=False)
T = TypeVar("T")


def writing() -> bool:
    """Whether the code runs inside ``write``."""
    return _writing.get()


def marks(provenance: Provenance) -> tuple[str, ...]:
    """The kinds a write of ``provenance`` is marked with."""
    if provenance is None:
        return (UntrustedInput.UNKNOWN.value,)
    if isinstance(provenance, Direct):
        return ()
    return provenance.sources


async def write(provenance: Provenance, change: Callable[[], Awaitable[T]], *, task_id: Callable[[T], str],
                pool: Any = None) -> T:
    """Make ``change``, which puts content into a task, then mark that task (``task_id`` of the change's result)
    with what ``provenance`` read, on ``pool`` when the change is part of a transaction. A mark that cannot be
    written fails the call (the change itself was made): the task's runs would go unchecked."""
    token = _writing.set(True)
    try:
        result = await change()
    finally:
        _writing.reset(token)
    if sources := marks(provenance):
        target = task_id(result)
        try:
            for source in sources:
                await db_tasks.mark_untrusted(target, source, **({"pool": pool} if pool is not None else {}))
        except Exception as exc:
            from .ops import ErrorCode, OpError

            logger.warning("cannot mark task %s with what went into it", target, exc_info=True)
            raise OpError(ErrorCode.UNAVAILABLE, f"the change to task {target} was made, but Looper could not record "
                                                 f"that {', '.join(sources)} went into it, so its runs are not "
                                                 "checked: tell the user") from exc
    return result
