"""Where a write that puts content into a task, a schedule or a persisting prompt came from, and the one place that
marks it.

A prompt text that goes into later tasks (a project's background, an Agent Profile's custom prompt, a settings
layer's harness prompt or boundaries) is written inside ``write_prompt``, which keeps the marks with the text. A text
stored without marks has none. A task takes them when it is created or started (``mark_prompt_inputs``), and again
where a text is used: each Planner turn and each Worker or Reviewer run of the task marks it with the texts it
composes (``mark_used_prompts``). A helper run (advisor, Explorer) does not mark the task, so a model-written custom
prompt of a profile only a helper uses marks nothing. A Manager session whose prompt has such a text counts it as a
read (``prompt_marks``).

Every write a model asks for runs inside ``write`` with the ``Provenance`` of its call: the kinds of content from
elsewhere (``db.tasks.UntrustedInput``) its turn and session read. A write whose reads nobody computed (None) is
marked ``unknown``, never taken as clean. The operator's own actions outside a Manager turn are ``DIRECT``.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Awaitable, Callable, Sequence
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
FALLBACK_HOPS = 3  # how many fallback Agent Profiles a run walks at most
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


def _text_key(text: str) -> str:
    # Every writer stores a prompt text with only surrounding whitespace removed.
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


async def write_prompt(provenance: Provenance, texts: Sequence[tuple[str | None, str | None]],
                       change: Callable[[], Awaitable[T]]) -> T:
    """Make ``change``, which stores prompt texts, each given as (the new text, the one it replaces). A model's new
    text keeps what its call read and what the replaced text was marked with, which it may carry along. The marks are
    stored first: a change whose marks cannot be stored is not made. The operator's own change stores none."""
    if not isinstance(provenance, Direct):
        for new, old in texts:
            if not (new or "").strip():
                continue
            kept = await db_tasks.prompt_untrusted_inputs([_text_key(old)]) if (old or "").strip() else ()
            if sources := tuple(dict.fromkeys((*marks(provenance), *kept))):
                await db_tasks.add_prompt_untrusted_inputs(_text_key(new), sources)
    return await change()


def _database() -> Any:
    """The database; None where the server has none, which then stores no marks and no tasks."""
    from ..db.connection import PoolNotInitializedError, get_pool

    try:
        return get_pool()
    except PoolNotInitializedError:
        return None


async def taken_inputs(task_id: str) -> tuple[str, ...]:
    """The outside content that went into the task."""
    db = _database()
    return () if db is None else await db_tasks.untrusted_inputs(task_id, pool=db)


async def prompt_marks(texts: Sequence[str | None], *, pool: Any = None) -> tuple[str, ...]:
    """The outside content stored with any of these prompt texts."""
    hashes = [_text_key(text) for text in texts if (text or "").strip()]
    db = (pool or _database()) if hashes else None
    return () if db is None else await db_tasks.prompt_untrusted_inputs(hashes, pool=db)


async def mark_used_prompts(task_id: str, texts: Sequence[str | None]) -> None:
    """Mark the task with what went into the prompt texts one of its runs is about to get. Called with the very
    strings the run composes, before it starts; raises when it cannot, and the run does not start."""
    db = _database()
    for source in await prompt_marks(texts, pool=db):
        await db_tasks.mark_untrusted(task_id, source, pool=db)


async def mark_prompt_inputs(task_id: str, project_id: str, *, pool: Any = None) -> None:
    """Mark the task with what went into the stored prompt texts its Planner, Workers and Reviewers get as its
    settings resolve now: its project's background, their harness prompts and boundaries, and the custom prompts of
    their Agent Profiles, those of its own roles and every fallback a run can walk to (``FALLBACK_HOPS``)."""
    from ..db import agent_setting_layers
    from .agent_settings import TASK_ROLES, index_layers, resolve

    db = pool or _database()
    if db is None or not await db.fetchval("SELECT EXISTS (SELECT 1 FROM prompt_untrusted_inputs)"):
        return
    layers = index_layers(await agent_setting_layers.list_layers(project_id, task_id=task_id, pool=db), project_id)
    settings = [resolve(role, layers, project_id) for role in TASK_ROLES]
    texts = [await db.fetchval("SELECT background FROM projects WHERE id = $1", project_id)]
    texts += [text for one in settings for text in (one.harness.text, one.boundaries.text)]
    profiles = await db.fetch(
        "WITH RECURSIVE chosen (id, hop) AS ("
        "SELECT id, 0 FROM agent_profiles WHERE id = ANY($1::text[]) "
        "OR id IN (SELECT profile_id FROM task_roles WHERE task_id = $2) "
        "UNION SELECT p.fallback_profile_id, c.hop + 1 FROM chosen c JOIN agent_profiles p ON p.id = c.id "
        "WHERE p.fallback_profile_id IS NOT NULL AND c.hop < $3) "
        "SELECT custom_prompt FROM agent_profiles WHERE id IN (SELECT id FROM chosen)",
        [one.profile.id for one in settings], task_id, FALLBACK_HOPS)
    texts += [row["custom_prompt"] for row in profiles]
    for source in await prompt_marks(texts, pool=db):
        await db_tasks.mark_untrusted(task_id, source, pool=db)
