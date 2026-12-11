"""Durable operator notices for vault commits whose owned branch could not be merged.

Each branch has its own setting row so concurrent writers cannot overwrite another
notice. Reads suppress a notice only once its commit is merged or its branch is
removed by the operator; they never clean up git state.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..db import connection
from . import vault

if TYPE_CHECKING:
    from .vault_commit import CommitResult

_PREFIX = "vault_commit.blocked."


async def record(result: CommitResult, *, repo: Path, db: Any = None) -> None:
    """Persist a blocked result before the writer finishes its durable bookkeeping.

    A caller already holding a database connection passes it here. Notification
    failures propagate so a blocked transaction cannot silently lose its notice.
    """
    if result.state != "blocked" or not result.branch:
        return
    key = _PREFIX + hashlib.sha256(f"{repo}\0{result.branch}".encode()).hexdigest()
    value = json.dumps({"repo": str(repo), "branch": result.branch, "worktree": str(result.worktree),
                        "commit": result.commit, "reason": str(result.reason)})
    await (db or connection.get_pool()).execute(
        "INSERT INTO system_settings (key, value) VALUES ($1, $2) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", key, value)


async def record_orphaned_commit(*, commit: str, candidate: str, repo: Path | None, db: Any = None) -> None:
    """Persist an operator attention notice when a memory commit landed after its candidate disappeared."""
    if not commit:
        return
    repo_text = str(repo) if repo is not None else ""
    key = _PREFIX + hashlib.sha256(f"{repo_text}\0orphaned\0{candidate}\0{commit}".encode()).hexdigest()
    value = json.dumps({
        "repo": repo_text,
        "branch": "",
        "worktree": "",
        "commit": commit,
        "candidate": candidate,
        "reason": f"candidate_deleted_after_commit: {candidate} was removed while commit {commit} landed",
        "orphaned": True,
    })
    await (db or connection.get_pool()).execute(
        "INSERT INTO system_settings (key, value) VALUES ($1, $2) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", key, value)


NO_LOCAL_REPOSITORY = "no local vault repository: the recorded directory is not available on this machine"


def _pending(value: dict[str, Any], *, local: bool = True) -> bool | None:
    """True when the branch still needs the operator, False when handled, None when there is no local repository
    to ask (the obs-srv backend, or the recorded directory is gone): git is not run and the notice stays."""
    if value.get("orphaned"):
        return True
    repo = Path(value["repo"])
    if not local or not repo.is_dir():
        return None
    # Distinguish an intentionally removed branch (handled) from an unreadable
    # repository (an attention source error, never an empty success).
    vault._git(repo, "rev-parse", "--git-dir")
    try:
        vault._git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{value['branch']}")
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1:
            return False
        raise
    if not value.get("commit"):
        return True
    try:
        vault._git(repo, "merge-base", "--is-ancestor", value["commit"], "HEAD")
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1:
            return True
        raise
    return False


async def pending(*, db: Any = None) -> list[dict[str, Any]]:
    """Unmerged, preserved branches, oldest first; an unreadable source raises."""
    rows = await (db or connection.get_pool()).fetch(
        "SELECT key, value, updated_at FROM system_settings WHERE key LIKE $1 ORDER BY updated_at, key",
        _PREFIX + "%")
    found = []
    config, _ = await vault.load_any() if rows else (None, None)
    local = config is None or config.backend == vault.FILES
    for row in rows:
        value = json.loads(row["value"])
        state = await asyncio.to_thread(_pending, value, local=local)
        if state is None:
            value["reason"] = f"{value.get('reason')}; {NO_LOCAL_REPOSITORY}"
            value["state"] = "no_local_repository"
        if state is not False:
            value["key"] = row["key"]
            value["since"] = row["updated_at"]
            found.append(value)
    return found
