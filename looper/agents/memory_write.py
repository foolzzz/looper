"""Confirmed memory -> an owned vault worktree -> a verified commit -> fast-forward.

The database is staging; the vault stays authoritative. No model participates in this path. An editor's unsaved
buffer can still overwrite a later write, and agents with shell access share the operator's OS permissions: these
are supported-operation boundaries, not a sandbox (memory-write-path RFC, section 6.6).
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import logging
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from ..db import connection, memory as store
from . import memory_model as model, memory_settings, vault, vault_commit, vault_obs_srv
from .ops import ErrorCode, OpError
from .advice_lint import _SECRETS

logger = logging.getLogger(__name__)
TICK_SECONDS = 10
MAX_ATTEMPTS = 3  # claims of one candidate before an unreachable obs-srv blocks it
SETTLE_SECONDS = 20.0  # how long to keep asking obs-srv's history for a write that timed out before calling it absent
SETTLE_INTERVAL = 2.0
STILL_WRITING_TIMEOUT_SECONDS = 10.0  # bound on the Git-phase DB check while vault locks are held
_ATTEMPT = re.compile(r"M-[0-9]{4,18}-a[1-9][0-9]*")
_BRANCH_PREFIX = "looper/memory/"
_active: MemoryWriteService | None = None


def wake() -> None:
    """Wake the local writer after a committed DM confirmation or retry."""
    if _active is not None:
        _active.wake()


class WriteFailure(Exception):
    """A fixed, public-safe reason: never git's output or a note's contents."""

    def __init__(self, state: str, reason: str, detail: str | None = None):
        self.state, self.reason = model.State(state), model.Reason(reason)
        self.detail = detail  # a fixed slug for the event's note, when the reason alone does not say it
        super().__init__(self.reason.value)


class _WriteAborted(Exception):
    """Candidate disappeared or changed identity before Git advanced."""


def subject(settings: model.MemorySettings, row: Mapping[str, Any]) -> str:
    return f"{settings.commit_prefix}: {model.format_id(row['id'])} {row['kind']} {row['title']}"


def validate_changes(config: vault.VaultConfig, settings: model.MemorySettings, kind: model.Kind | str,
                     changes: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Recheck the typed whitelist, rules, links, new-note frontmatter/index and secret bounds at each entry."""
    parsed = model.parse_changes(changes)
    target = settings.targets.get(model.Kind(kind))
    if target is None:
        raise ValueError("the memory kind has no configured target")
    rules = {*(PurePosixPath(p) for p in settings.rules_files),
             *([PurePosixPath(config.rules_file)] if config.rules_file else [])}
    root = PurePosixPath(settings.root)
    index = root / target.index if target.index else None
    for change in parsed:
        path = PurePosixPath(change["path"])
        if not path.is_relative_to(root):
            raise ValueError("a change leaves the memory root")
        rel = path.relative_to(root)
        if path in rules or path.name.upper() in {"AGENTS.MD", "CLAUDE.MD"}:
            raise ValueError("rules files are never memory targets")
        if model._passes_link(config.path, str(path)):
            raise ValueError("a change passes through a symbolic link")
        op = model.ChangeOp(change["op"])
        if target.shape is model.Shape.ENTRY:
            if str(rel) not in target.files or op not in (model.ChangeOp.APPEND_LINE, model.ChangeOp.REPLACE_LINE):
                raise ValueError("an entry target permits only line operations on its configured pages")
        elif not any(rel.is_relative_to(folder) for folder in target.folders):
            raise ValueError("a change is outside the kind's configured folders")
        if path == index and op is not model.ChangeOp.APPEND_LINE:
            raise ValueError("an index accepts append_line only")
        if op is model.ChangeOp.CREATE_NOTE:
            import yaml

            if any(char.isspace() for char in str(path)):
                raise ValueError("a new note's path cannot contain whitespace")
            if target.shape is not model.Shape.NOTE:
                raise ValueError("an entry target cannot create notes")
            if index and not any(item["op"] == "append_line" and item["path"] == str(index) for item in parsed):
                raise ValueError("a new note must update its index in the same revision")
            lines = change["content"].splitlines()
            if not lines or lines[0] != "---" or "---" not in lines[1:]:
                raise ValueError("a new note must have YAML frontmatter")
            try:
                frontmatter = yaml.safe_load("\n".join(lines[1:lines.index("---", 1)]))
            except yaml.YAMLError:
                raise ValueError("a new note's frontmatter is invalid YAML") from None
            if not isinstance(frontmatter, dict) or any(key not in frontmatter for key in settings.required_frontmatter):
                raise ValueError("a new note's frontmatter lacks required keys")
        if any(_SECRETS.search(change[key]) for key in ("content", "line", "new") if key in change):
            raise ValueError("Looper does not store credentials in memory")
    return parsed


class Snapshot:
    """Notes already read through obs-srv, standing in for the vault directory that ``replay`` and ``_read`` take:
    a path not in it is a note that does not exist (as far as the preview knows)."""

    def __init__(self, notes: Mapping[str, bytes | None] | None = None, shas: Mapping[str, str | None] | None = None):
        self.notes: dict[str, bytes | None] = dict(notes or {})
        self.shas: dict[str, str | None] = dict(shas or {})

    def get(self, path: str) -> bytes | None:
        return self.notes.get(path)


class Unknown(Exception):
    """obs-srv did not say whether a write happened: look at its history before trying again."""


def _read(root: Path | Snapshot, path: str) -> bytes | None:
    data = root.get(path) if isinstance(root, Snapshot) else vault_commit._read(root, path)
    if data is not None and len(data) > vault.READ_MAX_BYTES:
        raise ValueError("a memory target must be bounded UTF-8 text")
    return data


def _apply(change: Mapping[str, Any], before: bytes | None) -> bytes:
    op = model.ChangeOp(change["op"])
    if op is model.ChangeOp.CREATE_NOTE:
        if before is not None:
            raise WriteFailure("conflict", "base_changed")
        return change["content"].encode("utf-8")
    if before is None:
        raise WriteFailure("conflict", "base_changed" if op is model.ChangeOp.REPLACE_NOTE else "anchor_missing")
    if op is model.ChangeOp.REPLACE_NOTE:
        if hashlib.sha256(before).hexdigest() != change["base_sha256"]:
            raise WriteFailure("conflict", "base_changed")
        return change["content"].encode("utf-8")
    # Keep line endings and every unaffected byte, including final-newline and blank-line conventions.
    lines = before.decode("utf-8").splitlines(keepends=True)
    bare = [line.rstrip("\r\n") for line in lines]
    if op is model.ChangeOp.REPLACE_LINE:
        if bare.count(change["old"]) != 1:
            raise WriteFailure("conflict", "anchor_missing")
        at = bare.index(change["old"])
        lines[at] = change["new"] + lines[at][len(bare[at]):]
    else:
        start, end = 0, len(lines)
        if change["under"] is not None:
            if bare.count(change["under"]) != 1:
                raise WriteFailure("conflict", "anchor_missing")
            start = bare.index(change["under"]) + 1
            heading = re.match(r"^(#{1,6})\s", change["under"])
            level = len(heading[1]) if heading else 6
            end = next((i for i in range(start, len(lines))
                        if (match := re.match(r"^(#{1,6})\s", bare[i])) and len(match[1]) <= level), len(lines))
        if change["line"] in bare[start:end]:
            return before
        at = next((i + 1 for i in range(end - 1, start - 1, -1) if bare[i].strip()), start)
        ending = "\r\n" if b"\r\n" in before else "\n"
        if at and not lines[at - 1].endswith(("\r", "\n")):
            lines[at - 1] += ending
        lines.insert(at, change["line"] + ending)
    return "".join(lines).encode("utf-8")


def replay(root: Path | Snapshot, changes: Sequence[Mapping[str, Any]]) -> tuple[dict[str, bytes], dict[str, bytes | None]]:
    """Preview sequential operations against current files without writing. Paths are knowledge-vault-relative."""
    before: dict[str, bytes | None] = {}
    after: dict[str, bytes] = {}
    for change in model.parse_changes(changes):
        path = change["path"]
        if path not in before:
            before[path] = _read(root, path)
        after[path] = _apply(change, after.get(path, before[path]))
    return after, before


def _obs(config: vault.VaultConfig) -> bool:
    return config.backend == vault.OBS_SRV


async def source(config: vault.VaultConfig, paths: Sequence[str]) -> Path | Snapshot:
    """What ``replay`` reads from: the vault directory, or (obs-srv) the named notes read now. ``OpError`` when
    obs-srv cannot be asked; ``ValueError`` for a note that is not bounded UTF-8 text."""
    if not _obs(config):
        return config.path
    snapshot = Snapshot()
    for path in dict.fromkeys(paths):
        note = await vault_obs_srv.read_note(config, path)
        if note.data is not None and len(note.data) > vault.READ_MAX_BYTES:
            raise ValueError("a memory target must be bounded UTF-8 text")
        snapshot.notes[path], snapshot.shas[path] = note.data, note.sha256
    return snapshot


async def replay_for(config: vault.VaultConfig, changes: Sequence[Mapping[str, Any]]):
    """``replay`` of ``changes`` against the vault as it is now, off the event loop. Raises what replay raises, and
    ``OpError`` when obs-srv cannot be asked."""
    parsed = model.parse_changes(changes)
    root = await source(config, [change["path"] for change in parsed])
    return await asyncio.to_thread(replay, root, parsed)


def snapshot_of(refs: Mapping[str, Any]) -> Snapshot:
    """The notes a draft was shown (its references), as the root for checking the draft's changes."""
    return Snapshot({ref.path: ref.content.encode("utf-8") for ref in refs.values()})


_replace = vault_commit._replace
_git_bytes = vault_commit._git_bytes


def _preflight(repo: Path, settings: model.MemorySettings, paths: list[str]) -> None:
    try:
        branch = vault._git(repo, "symbolic-ref", "--short", "-q", "HEAD")
    except subprocess.CalledProcessError:
        raise WriteFailure("blocked", "detached_head") from None
    if branch != settings.branch:
        raise WriteFailure("blocked", "branch_mismatch")
    for name in memory_settings.OPERATION_FILES:
        if (repo / vault._git(repo, "rev-parse", "--git-path", name)).exists():
            raise WriteFailure("blocked", "operation_in_progress")
    if paths and vault._git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching", "--", *paths):
        raise WriteFailure("blocked", "dirty_target")


def _trailers(message: str) -> dict[str, str]:
    """Only the final trailer paragraph counts; duplicate keys are invalid, and prefixes never match ids."""
    paragraph = message.strip().rsplit("\n\n", 1)[-1]
    result = {}
    for line in paragraph.splitlines():
        key, sep, value = line.partition(": ")
        if not sep or key in result:
            return {}
        result[key] = value
    return result


def _expected_trailers(row: Mapping[str, Any]) -> dict[str, str]:
    return {"Looper-Candidate": model.format_id(row["id"]), "Looper-Revision": str(row["revision"]),
            "Looper-Attempt": str(row["attempts"]), "Looper-Content-Sha256": row["content_hash"]}


def commit_message(settings: model.MemorySettings, found: Mapping[str, Any]) -> str:
    row = found["candidate"]
    sources = []
    for source in found["sources"]:
        if source["kind"] == "journal":
            sources.append(f"任务 {source['task_id']}")
        elif source["kind"] == "lead":
            sources.append(f"线索 lead-{source['lead_id']} · {source.get('lead_chat') or '消息会话'}")
        else:
            when = source["said_at"].strftime("%Y-%m-%d %H:%M UTC") if source["said_at"] else ""
            sources.append(f"{source['channel']} · {when}（Manager 对话）")
    confirm = found["confirmation"]
    at = confirm["created_at"].strftime("%Y-%m-%d %H:%M UTC")
    trailers = "\n".join(f"{key}: {value}" for key, value in _expected_trailers(row).items())
    return f"{subject(settings, row)}\n\n来源：{'；'.join(sources)}\n确认：{at}，{confirm['via']}\n\n{trailers}\n"


def _verify(repo: Path, commit: str, expected: Mapping[str, bytes], paths: set[str],
            row: Mapping[str, Any], settings: model.MemorySettings, *, check_worktree: bool = False) -> None:
    changed = set(filter(None, vault._git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", commit).split("\0")))
    message = vault._git(repo, "show", "-s", "--format=%B", commit)
    if changed != paths or _trailers(message) != _expected_trailers(row) or message.splitlines()[0] != subject(settings, row):
        raise WriteFailure("blocked", "commit_mismatch")
    for path, data in expected.items():
        mode = vault._git(repo, "ls-tree", commit, "--", path).split(" ", 1)[0]
        parent_mode = vault._git(repo, "ls-tree", f"{commit}^", "--", path).split(" ", 1)[0] or "100644"
        if mode not in ("100644", "100755") or mode != parent_mode or _git_bytes(repo, "show", f"{commit}:{path}") != data:
            raise WriteFailure("blocked", "commit_mismatch")
        if check_worktree and _read(repo, path) != data:
            raise WriteFailure("blocked", "commit_mismatch")


def _names(row: Mapping[str, Any], repo: Path, settings: model.MemorySettings, runtime_root: Path):
    name = f"{model.format_id(row['id'])}-a{row['attempts']}"
    where = memory_settings.worktree_root(settings, runtime_root)
    assert where is not None
    return where / name / repo.name, _BRANCH_PREFIX + name


_remove = vault_commit._remove


def _write(config: vault.VaultConfig, settings: model.MemorySettings, found: Mapping[str, Any],
           repo: Path, runtime_root: Path, still_writing: Callable[[], bool] | None = None) -> str | None:
    if still_writing is not None and not still_writing():
        raise _WriteAborted("candidate_gone")
    row, revision = found["candidate"], found["revision"]
    changes = validate_changes(config, settings, row["kind"], revision["changes"])
    if model.content_hash(row["id"], subject(settings, row), changes) != row["confirmed_hash"]:
        raise WriteFailure("blocked", "commit_mismatch")
    relative_vault = config.path.relative_to(repo)
    paths = [str(relative_vault / change["path"]) for change in changes]
    _preflight(repo, settings, paths)
    try:
        # check-ignore does not support --literal-pathspecs; the existing stdin helper treats paths literally.
        ignored = memory_settings._ignored(repo, [Path(path) for path in paths], by_patterns=False)
    except RuntimeError as error:
        if isinstance(error.__cause__, subprocess.TimeoutExpired):
            raise WriteFailure("blocked", "git_timeout") from None
        raise WriteFailure("blocked", "git_failed") from None
    if ignored:
        raise WriteFailure("blocked", "vault_problem")
    where = memory_settings.worktree_root(settings, runtime_root)
    if where is None or memory_settings._worktree_problem(where, repo):
        raise WriteFailure("blocked", "vault_problem")
    worktree, branch = _names(row, repo, settings, runtime_root)

    def prepare(work_config):
        validate_changes(work_config, settings, row["kind"], changes)
        return replay(work_config.path, changes)

    def preflight():
        try:
            _preflight(repo, settings, paths)
        except WriteFailure as failure:
            raise vault_commit.TransactionBlocked(failure.reason.value) from None

    def before_advance():
        if still_writing is not None and not still_writing():
            raise vault_commit.TransactionAborted("candidate_gone")

    result = vault_commit.transaction(
        config, [change["path"] for change in changes], commit_message(settings, found), prepare=prepare,
        runtime_root=runtime_root, worktree_root=where, worktree=worktree, branch=branch,
        checked_branch=settings.branch, preflight=preflight, before_advance=before_advance,
        verify=lambda root, sha, expected, changed, **kw: _verify(root, sha, expected, changed, row, settings, **kw),
        refresh_on_advance=True)
    if result.state is vault_commit.CommitState.ABORTED:
        raise _WriteAborted(result.reason or "candidate_gone")
    if result.state is vault_commit.CommitState.BLOCKED:
        failure = WriteFailure("conflict" if result.reason == "target_changed" else "blocked", result.reason)
        failure.result = result
        raise failure
    return result.commit


REASON_MAX_CHARS = 200  # obs-srv rejects a longer one-line commit reason with 400
_ORIGIN_MAX_CHARS = 100
_TITLE_MAX_CHARS = 120
_ORIGIN_MIN_CHARS = 40  # the origin gives way to the title down to this many characters, then the title is cut


def _origin(found: Mapping[str, Any], limit: int = _ORIGIN_MAX_CHARS) -> str:
    """Where a candidate came from, for the commit reason: its task ids, leads or the Manager's chat. Over ``limit``
    characters the first names stay and the rest become "+N more" (a name is never cut in half)."""
    names: list[str] = []
    for source in found["sources"]:
        name = (f"task {source['task_id']}" if source["kind"] == "journal"
                else f"lead-{source['lead_id']}" if source["kind"] == "lead" else "manager")
        if name not in names:
            names.append(name)
    names = names or ["manager"]
    full = ", ".join(names)
    if len(full) <= limit:
        return full
    for keep in range(len(names) - 1, 0, -1):
        short = f"{', '.join(names[:keep])} +{len(names) - keep} more"
        if len(short) <= limit:
            return short
    return f"{names[0]} +{len(names) - 1} more"[:max(limit, 1)]


def reason_marker(row: Mapping[str, Any]) -> str:
    return f"{model.format_id(row['id'])} a{row['attempts']} rev{row['revision']} {row['content_hash'][:12]}"


def reason_pattern(row: Mapping[str, Any]) -> re.Pattern[str]:
    """What any attempt's reason of this candidate revision and content has in common: a write that timed out under
    an earlier attempt may still land, and is this write."""
    return re.compile(rf"(?<![0-9A-Za-z-]){re.escape(model.format_id(row['id']))} a[1-9][0-9]* "
                      rf"rev{row['revision']} {re.escape(row['content_hash'][:12])}(?![0-9a-f])")


def reason_line(found: Mapping[str, Any]) -> str:
    """The one-line commit reason obs-srv takes (at most ``REASON_MAX_CHARS`` characters), like the files backend's
    ``looper: <task> <who>:``: the origin and the writer's role, then the candidate, attempt, revision and content
    hash that recovery looks for in the history (never shortened), then the title. When the line is too long the
    origin is shortened first and then the title is cut with an ellipsis at a character boundary."""
    row = found["candidate"]
    marker = reason_marker(row)
    title = " ".join(str(row["title"]).split())[:_TITLE_MAX_CHARS]
    fixed = len(f"looper:  memory: {marker}: ")
    origin = _origin(found, min(_ORIGIN_MAX_CHARS, max(REASON_MAX_CHARS - fixed - len(title), _ORIGIN_MIN_CHARS)))
    room = REASON_MAX_CHARS - fixed - len(origin)
    if len(title) > room:
        title = title[:max(room - 1, 0)].rstrip() + "…" if room > 0 else ""
    return f"looper: {origin} memory: {marker}: {title}"


class Retry(Exception):
    """obs-srv was not reached, or said to slow down: nothing was written, so the write can be tried again."""


class _StillWritingCheckFailed(RuntimeError):
    """Transient database error while checking whether a claimed candidate is still in writing."""


def _refused(error: OpError) -> WriteFailure:
    """A definite answer: nothing was written."""
    if error.code is ErrorCode.CONFLICT:
        return WriteFailure("conflict", "base_changed", "base_changed")
    detail = ("obs_srv_token_rejected" if isinstance(error, vault_obs_srv.TokenRejected)
              else "obs_srv_forbidden" if error.code is ErrorCode.FORBIDDEN else "obs_srv_refused")
    if isinstance(error, vault_obs_srv.WriteScopeRefused):
        # Only validated space names reach the note (never the server's text, which could name paths).
        detail += ": writable spaces " + ", ".join(error.writable_spaces)
    return WriteFailure("blocked", "vault_problem", detail)


def _unreached(error: OpError) -> bool:
    """A read that failed for a reason that may pass (nothing is written by a read)."""
    return error.code in (ErrorCode.UNAVAILABLE, ErrorCode.RATE_LIMITED) and not isinstance(
        error, vault_obs_srv.TokenRejected)


async def _write_obs_srv(config: vault.VaultConfig, settings: model.MemorySettings, found: Mapping[str, Any]) -> str | None:
    """Read the notes, replay the confirmed changes over them, and write the result in one all-or-nothing
    ``/v1/apply`` whose sha256 checks make a note changed since the read a conflict. The commit id; None when the
    changes were already there. ``Retry``: nothing was written and obs-srv may answer later. ``Unknown``: the
    write may or may not have happened."""
    row, revision = found["candidate"], found["revision"]
    changes = validate_changes(config, settings, row["kind"], revision["changes"])
    if model.content_hash(row["id"], subject(settings, row), changes) != row["confirmed_hash"]:
        raise WriteFailure("blocked", "commit_mismatch")
    try:
        snapshot = await source(config, [change["path"] for change in changes])
        after, before = replay(snapshot, changes)
    except OpError as error:
        if _unreached(error):
            raise Retry from error
        raise _refused(error) from error
    changed = [path for path in after if after[path] != before[path]]
    if not changed:
        return None
    try:
        commit = await vault_obs_srv.apply_writes(
            config, [(path, after[path].decode("utf-8"), snapshot.shas.get(path)) for path in changed],
            reason_line(found))
    except vault_obs_srv.Undecided as error:
        raise Unknown from error
    except vault_obs_srv.Transient as error:
        raise Retry from error
    except OpError as error:
        failure = _refused(error)
        if failure.state is model.State.CONFLICT:
            # An earlier attempt that timed out may have landed after all: that is this write, not a conflict.
            late = await _recover_obs_srv(config, settings, found, settle=0.0)
            if late is not None:
                return late
        raise failure from error
    if commit is None:
        # Written, but the space keeps no commit: a written memory has to name one.
        raise WriteFailure("blocked", "vault_problem", "vault_problem")
    return commit


async def _history_marks(config: vault.VaultConfig, paths: Sequence[str], pattern: re.Pattern[str]):
    histories = {path: await vault_obs_srv.history(config, path) for path in paths}
    marked = {path: next((i for i, entry in enumerate(entries) if pattern.search(str(entry.get("subject", "")))), None)
              for path, entries in histories.items()}
    return histories, marked


async def _recover_obs_srv(config: vault.VaultConfig, settings: model.MemorySettings, found: Mapping[str, Any], *,
                           settle: float = 0.0) -> str | None:
    """The commit a write left in obs-srv's history (its reason names the candidate, revision and hash), verified
    against the confirmed changes; None when no write happened. A write that timed out may still be in flight in
    obs-srv, so with ``settle`` the history is asked again every ``SETTLE_INTERVAL`` for that many seconds before
    the write is called absent. ``Unknown`` when obs-srv cannot be asked."""
    row = found["candidate"]
    changes = validate_changes(config, settings, row["kind"], found["revision"]["changes"])
    if model.content_hash(row["id"], subject(settings, row), changes) != row["confirmed_hash"]:
        raise WriteFailure("blocked", "commit_mismatch")
    pattern = reason_pattern(row)
    paths = list(dict.fromkeys(change["path"] for change in changes))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settle
    try:
        while True:
            histories, marked = await _history_marks(config, paths, pattern)
            commits = {histories[path][i]["hash"] for path, i in marked.items() if i is not None}
            if commits:
                # The notes' histories are asked one after the other: a commit that landed in between shows in
                # some and not in others. Once it is seen, ask again so that every note it touched shows it.
                histories, marked = await _history_marks(config, paths, pattern)
                commits = {histories[path][i]["hash"] for path, i in marked.items() if i is not None}
                break
            if loop.time() >= deadline:
                break
            await asyncio.sleep(max(0.0, min(SETTLE_INTERVAL, deadline - loop.time())))
        if not commits:
            return None
        if len(commits) != 1:
            raise WriteFailure("blocked", "commit_mismatch")
        commit = commits.pop()
        notes: dict[str, bytes | None] = {}
        actual: dict[str, bytes | None] = {}
        for path in paths:
            if marked[path] is None:
                note = await vault_obs_srv.read_note(config, path)
                notes[path] = actual[path] = note.data
                continue
            entries, at = histories[path], marked[path]
            older = entries[at + 1]["hash"] if at + 1 < len(entries) and entries[at]["change"] != "A" else None
            notes[path] = (await vault_obs_srv.history_read(config, path, older)).data if older else None
            actual[path] = (await vault_obs_srv.history_read(config, path, commit)).data
    except (OpError, KeyError, TypeError, ValueError) as error:
        raise Unknown from error
    try:
        after, before = replay(Snapshot(notes), changes)
    except WriteFailure:
        raise WriteFailure("blocked", "commit_mismatch") from None
    for path in paths:
        if after[path] != actual[path]:
            raise WriteFailure("blocked", "commit_mismatch")
    return commit


_thread_lock = vault_commit.thread_lock


def _try_acquire_repo_lock(repo: Path) -> int | None:
    """Non-blocking cross-process lock inside git-common-dir so git runs never pin a DB pool connection."""
    lock_dir = Path(vault._git(repo, "rev-parse", "--git-common-dir"))
    if not lock_dir.is_absolute():
        lock_dir = repo / lock_dir
    fd = os.open(lock_dir / "looper-memory-write.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _release_repo_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@asynccontextmanager
async def _db_conn(db: Any):
    if hasattr(db, "acquire"):
        async with db.acquire() as conn:
            yield conn
    else:
        yield db


class MemoryWriteService:
    """One writer per git repository across processes, polling and immediately woken after confirmation.

    Stop waits for the current filesystem transaction, keeping both locks until its database readback is durable.
    Cancelling a to_thread future would release the advisory lock while git was still running.
    """

    def __init__(self, runtime_root: Path, *, db: Any = None, drain: Any = None):
        self.runtime_root, self.db, self.drain = runtime_root, db, drain
        self._woken = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._stopping = False
        self._busy = False
        self._pass_lock = asyncio.Lock()
        self._reconciled: set[str] = set()

    def wake(self) -> None:
        self._woken.set()

    def drain_waiting(self) -> int:
        return int(self._busy)

    async def start(self) -> None:
        global _active
        if self._task is None:
            _active = self
            self._stopping = False
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        global _active
        if _active is self:
            _active = None
        self._stopping = True
        self.wake()
        if self._task is not None:
            await asyncio.shield(self._task)
            self._task = None

    async def _loop(self) -> None:
        while not self._stopping:
            self._woken.clear()
            try:
                processed = await self.run_once()
            except Exception:
                logger.warning("memory write pass failed; deferred")
                processed = False
            if not processed and not self._stopping:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._woken.wait(), TICK_SECONDS)

    @asynccontextmanager
    async def _locked(self):
        # Check the raw switch first: disabled means no filesystem inspection, git, cleanup or state transitions.
        raw = await memory_settings.stored(self.db)
        if raw is None or raw.get("enabled") is not True:
            yield None
            return
        config, _ = await vault.load_any()
        git_timeout = False
        if config is None:
            # A broken vault cannot supply a repository lock. Use the configured path only as a lock identity.
            key_text = "invalid-vault"
            repo = None
        elif _obs(config):
            # One writer per obs-srv vault: obs-srv has no repository here to lock.
            key_text = f"obs-srv:{config.obs_url}#{config.vault_name or ''}"
            repo = None
        else:
            try:
                repo = await asyncio.to_thread(vault._git_root_sync, config.path)
            except subprocess.TimeoutExpired:
                repo, git_timeout = None, True
            key_text = str(repo.resolve() if repo else config.path)
        pool = self.db or connection.get_pool()
        if repo is not None:
            try:
                lock_fd = await asyncio.to_thread(_try_acquire_repo_lock, repo)
            except subprocess.TimeoutExpired:
                repo, git_timeout = None, True
            except (subprocess.CalledProcessError, OSError):
                repo = None
            else:
                if lock_fd is None:
                    yield None
                    return
                try:
                    # Reload after acquiring the cross-process lock: settings may have changed while waiting.
                    latest = await memory_settings.stored(pool)
                    latest_config, _ = await vault.load_any()
                    if latest != raw or latest_config != config:
                        yield None
                        return
                    try:
                        settings = model.check_settings(raw, config) if config else None
                        problem = None if settings else "vault_problem"
                    except (ValueError, OSError):
                        settings, problem = None, "vault_problem"
                    yield pool, config, settings, problem, repo
                finally:
                    await asyncio.to_thread(_release_repo_lock, lock_fd)
                return
        # No valid git repo (broken vault / not git / git timeout): no git work runs, so a short PG advisory lock suffices.
        key = int.from_bytes(hashlib.sha256(key_text.encode()).digest()[:8], "big", signed=True)
        async with pool.acquire() as conn:
            if not await conn.fetchval("SELECT pg_try_advisory_lock($1::bigint)", key):
                yield None
                return
            try:
                # Reload after acquiring the cross-process lock: settings may have changed while waiting.
                latest = await memory_settings.stored(conn)
                latest_config, _ = await vault.load_any()
                if latest != raw or latest_config != config:
                    yield None
                    return
                try:
                    settings = model.check_settings(raw, config) if config else None
                    problem = None if settings else "vault_problem"
                except (ValueError, OSError):
                    settings, problem = None, "vault_problem"
                if git_timeout:
                    problem = "git_timeout"
                yield conn, config, settings, problem, repo
            finally:
                await conn.execute("SELECT pg_advisory_unlock($1::bigint)", key)

    async def _move(self, conn, cid, to, action, **kwargs):
        async with conn.transaction():
            return await store.transition(conn, cid, to, action=action, actor="system", via="system",
                                          now=datetime.now(timezone.utc), **kwargs)

    async def _finish(self, conn, row, commit):
        async with conn.transaction():
            await store.transition(conn, row["id"], "written", action="write", actor="system", via="system",
                                   now=datetime.now(timezone.utc), commit_sha=commit)
            await conn.execute("UPDATE message_leads SET state = 'promoted', promoted_kind = 'vault_proposal', "
                               "promoted_ref = $2, superseded_by = NULL, marked_via = NULL, marked_note = NULL, "
                               "check_verdict = CASE WHEN check_verdict = 'drop' THEN NULL ELSE check_verdict END, "
                               "updated_at = now() WHERE id IN "
                               "(SELECT lead_id FROM memory_candidate_sources WHERE candidate_id = $1)",
                               row["id"], model.format_id(row["id"]))
        from . import memory_closeout
        await memory_closeout.note_written(conn, row, commit)

    async def _failure(self, conn, row, failure, *, repo: Path | None = None):
        if getattr(failure, "result", None) is not None and failure.result.branch:
            from . import vault_commit_attention
            if repo is None:
                config, _ = await vault.load_any()
                repo = (await asyncio.to_thread(vault._git_root_sync, config.path)
                        if config is not None and not _obs(config) else None)
            if repo is not None:
                await vault_commit_attention.record(failure.result, repo=repo, db=conn)
        action = {model.State.BLOCKED: "block", model.State.CONFLICT: "conflict"}[failure.state]
        await self._move(conn, row["id"], failure.state, action, reason=failure.reason,
                         note=failure.detail or failure.reason.value)
        logger.warning("memory candidate=%s state=%s reason=%s", model.format_id(row["id"]), failure.state, failure.reason)
        if failure.state is model.State.CONFLICT:
            # Queue at most one automatic redraft, even across restarts; PR4 consumes drafting.
            count = await conn.fetchval("SELECT count(*) FROM memory_candidate_events WHERE candidate_id = $1 "
                                        "AND action = 'redraft' AND actor_kind = 'system'", row["id"])
            if count == 0:
                await self._move(conn, row["id"], "drafting", "redraft")

    async def run_once(self) -> bool:
        async with self._pass_lock:
            if self.drain is not None and self.drain.draining:
                return False
            raw = await memory_settings.stored(self.db)
            if raw is None or raw.get("enabled") is not True:
                return False
            self._busy = True
            task = asyncio.create_task(self._run_once())
            cancelled = False
            try:
                # Every cancellation must wait for git AND durable readback before releasing either lock.
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        cancelled = True
                result = task.result()
                if cancelled:
                    raise asyncio.CancelledError
                return result
            finally:
                self._busy = False

    async def _run_once(self) -> bool:
        if self.drain is not None and self.drain.draining:
            return False
        async with self._locked() as context:
            if context is None:
                return False
            db, config, settings, problem, repo = context
            obs = config is not None and _obs(config)
            if config is None or settings is None or (repo is None and not obs):
                reason = ("git_timeout" if problem == "git_timeout" else
                          "vault_problem" if config is None or settings is None else "not_git")
                async with _db_conn(db) as conn:
                    writing = await conn.fetch("SELECT id FROM memory_candidates WHERE destination='vault' AND state='writing'")
                for record in writing:
                    async with _db_conn(db) as conn:
                        async with self._candidate(conn, record["id"]) as found:
                            if found is not None:
                                await self._failure(conn, found["candidate"], WriteFailure("blocked", reason), repo=repo)
            if (repo is not None or obs) and settings is not None:
                if obs:
                    # obs-srv has no startup state to rebuild: a write left unknown is asked about on every pass
                    # until obs-srv answers, however many passes that takes.
                    await self._reconcile(db, config, settings, repo)
                else:
                    identity = str(repo)
                    if identity not in self._reconciled:
                        await self._reconcile(db, config, settings, repo)
                        self._reconciled.add(identity)
                    await self._cleanup(db, config, settings, repo)
            if self._stopping or (self.drain is not None and self.drain.draining):
                return False
            if obs and settings is not None:
                async with _db_conn(db) as conn:
                    has_writing = await conn.fetchval(
                        "SELECT EXISTS(SELECT 1 FROM memory_candidates WHERE destination = 'vault' AND state = 'writing')")
                if has_writing:
                    return False  # a write whose outcome obs-srv has not told yet: ask again on the next tick
            async with _db_conn(db) as conn:
                async with conn.transaction():
                    candidate = await conn.fetchrow("SELECT id, attempts FROM memory_candidates WHERE destination = 'vault' "
                                              "AND state = 'confirmed' ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1")
                    if candidate is None:
                        return False
                    cid = candidate["id"]
                    await store.transition(conn, cid, "writing", action="claim", actor="system", via="system",
                                                 now=datetime.now(timezone.utc),
                                                 note=f"{_BRANCH_PREFIX}{model.format_id(cid)}-a{candidate['attempts'] + 1}")
            return not await self._attempt(db, config, settings, problem, repo, cid)

    @asynccontextmanager
    async def _candidate(self, conn, cid):
        async with conn.transaction():
            # Lock configuration, leads, and candidate in deterministic order for the short DB phase.
            await conn.fetch("SELECT key FROM system_settings WHERE key = ANY($1::text[]) ORDER BY key FOR SHARE",
                             [model.SETTING_KEY, vault.SETTING_KEY])
            await conn.fetch("SELECT id FROM message_leads WHERE id IN "
                             "(SELECT lead_id FROM memory_candidate_sources WHERE candidate_id = $1) "
                             "ORDER BY id FOR UPDATE", cid)
            row = await conn.fetchrow("SELECT * FROM memory_candidates WHERE id = $1 FOR UPDATE", cid)
            yield await store.get(cid, db=conn) if row is not None and row["state"] == "writing" else None

    async def _attempt(self, db, config, settings, problem, repo, cid) -> bool:
        """Write one claimed candidate. True when the write was deferred (obs-srv was not reached): the caller
        waits a tick before the next claim."""
        # Transaction 1: short snapshot and pre-check; releases DB connection and row locks before git or obs-srv runs.
        found = None
        expected_identity = None
        obs = config is not None and _obs(config)
        try:
            async with _db_conn(db) as conn:
                async with self._candidate(conn, cid) as snapshot:
                    if snapshot is None:
                        return False
                    row = snapshot["candidate"]
                    pre_failure: WriteFailure | None = None
                    try:
                        if problem == "git_timeout":
                            raise WriteFailure("blocked", "git_timeout")
                        if config is None or settings is None or problem:
                            raise WriteFailure("blocked", "vault_problem")
                        if repo is None and not obs:
                            raise WriteFailure("blocked", "not_git")
                        current_config, _ = await vault.load_any()
                        raw = await memory_settings.stored(conn)
                        try:
                            checked = model.check_settings(raw, config) if raw is not None else None
                        except (ValueError, OSError):
                            raise WriteFailure("blocked", "vault_problem") from None
                        if current_config != config or checked != settings:
                            raise WriteFailure("blocked", "vault_problem")
                        snapshot["confirmation"] = dict(await conn.fetchrow(
                            "SELECT * FROM memory_candidate_events WHERE id = $1", row["confirmed_event_id"]))
                        for source in snapshot["sources"]:
                            if source["kind"] == "lead":
                                source["lead_chat"] = await conn.fetchval(
                                    "SELECT string_agg(DISTINCT NULLIF(c.name, ''), ', ') FROM message_lead_sources s "
                                    "JOIN source_events e ON e.seq = s.event_seq JOIN source_chats c "
                                    "ON (c.source_id, c.chat_id) = (e.source_id, e.chat_id) WHERE s.lead_id = $1",
                                    source["lead_id"])
                    except WriteFailure as error:
                        pre_failure = error
                    if pre_failure is not None:
                        await self._failure(conn, row, pre_failure, repo=repo)
                        return False
                    found = snapshot
                    expected_identity = (row["attempts"], row["revision"], row["confirmed_hash"])

            # Git worktree or obs-srv phase: outside any DB transaction and without holding a pool connection.
            commit: str | None = None
            failure: WriteFailure | None = None
            aborted = False
            unknown = False
            deferred = False
            try:
                if obs:
                    commit = await _write_obs_srv(config, settings, found)
                else:
                    loop = asyncio.get_running_loop()

                    async def _candidate_still_writing() -> bool:
                        async with _db_conn(db) as conn:
                            current = await conn.fetchrow(
                                "SELECT state, attempts, revision, confirmed_hash FROM memory_candidates WHERE id = $1",
                                cid)
                        if current is None or current["state"] != "writing":
                            return False
                        return (current["attempts"], current["revision"], current["confirmed_hash"]) == expected_identity

                    def still_writing() -> bool:
                        future = asyncio.run_coroutine_threadsafe(_candidate_still_writing(), loop)
                        try:
                            return future.result(timeout=STILL_WRITING_TIMEOUT_SECONDS)
                        except Exception as error:
                            future.cancel()
                            raise _StillWritingCheckFailed("failed to verify candidate writing state") from error

                    commit = await asyncio.to_thread(_write, config, settings, found, repo, self.runtime_root,
                                                     still_writing)
            except _StillWritingCheckFailed as error:
                raise (error.__cause__ if error.__cause__ is not None else error) from None
            except _WriteAborted:
                aborted = True
            except WriteFailure as error:
                failure = error
            except Unknown:
                unknown = True
            except Retry:
                deferred = True
            except subprocess.TimeoutExpired:
                failure = WriteFailure("blocked", "git_timeout")
            except subprocess.CalledProcessError:
                failure = WriteFailure("blocked", "git_failed")
            except (ValueError, OSError):
                failure = WriteFailure("blocked", "vault_problem")

            if aborted:
                logger.warning("memory candidate=%s disappeared or left writing before git advance",
                               model.format_id(cid))
                return False

            if unknown:
                # obs-srv did not say whether the write happened: settle it from its history, never write twice.
                await self._reconcile_one(db, config, settings, repo, cid, settle=SETTLE_SECONDS)
                return False

            # Transaction 2: short reconciliation writeback.
            async with _db_conn(db) as conn:
                async with self._candidate(conn, cid) as latest:
                    if latest is None:
                        if commit is not None:
                            from . import vault_commit_attention

                            await vault_commit_attention.record_orphaned_commit(
                                commit=commit, candidate=model.format_id(cid), repo=repo, db=conn)
                            logger.warning(
                                "memory candidate=%s disappeared or left writing after commit=%s landed; "
                                "recorded operator attention",
                                model.format_id(cid), commit)
                        else:
                            logger.warning("memory candidate=%s disappeared or left writing before commit reconciliation",
                                           model.format_id(cid))
                        return deferred
                    latest_row = latest["candidate"]
                    if (latest_row["attempts"], latest_row["revision"], latest_row["confirmed_hash"]) != expected_identity:
                        if commit is not None:
                            from . import vault_commit_attention

                            await vault_commit_attention.record_orphaned_commit(
                                commit=commit, candidate=model.format_id(cid), repo=repo, db=conn)
                            logger.warning(
                                "memory candidate=%s changed concurrently after commit=%s landed; "
                                "recorded operator attention",
                                model.format_id(cid), commit)
                        else:
                            logger.warning("memory candidate=%s changed concurrently before commit reconciliation",
                                           model.format_id(cid))
                        return deferred
                    if deferred:
                        if latest_row["attempts"] < MAX_ATTEMPTS:
                            await self._move(conn, cid, "confirmed", "recover")
                        else:
                            await self._failure(conn, latest_row,
                                                WriteFailure("blocked", "vault_problem", "obs_srv_unavailable"),
                                                repo=repo)
                    elif failure is not None:
                        await self._failure(conn, latest_row, failure, repo=repo)
                    elif commit is None:
                        await self._move(conn, cid, "dropped", "drop", reason="duplicate")
                    else:
                        await self._finish(conn, latest_row, commit)
            return deferred
        except BaseException:
            # Force the next pass to reconcile this repo so a writeback timeout/failure never strands `writing`.
            if repo is not None:
                self._reconciled.discard(str(repo))
            raise

    async def reconcile(self) -> None:
        async with self._locked() as context:
            if context is not None:
                db, config, settings, _, repo = context
                if (repo is not None or (config is not None and _obs(config))) and settings is not None:
                    await self._reconcile(db, config, settings, repo)

    async def _reconcile(self, db, config, settings, repo):
        # Implemented below, sharing the exact verifier used before and after a normal merge.
        async with _db_conn(db) as conn:
            rows = await conn.fetch("SELECT id FROM memory_candidates WHERE destination = 'vault' AND state = 'writing'")
        for record in rows:
            # A write the previous process sent may still land: wait for its own id as long as the timeout path does.
            await self._reconcile_one(db, config, settings, repo, record["id"], settle=SETTLE_SECONDS)

    async def _reconcile_one(self, db, config, settings, repo, cid, *, settle: float = 0.0):
        # Transaction 1: short snapshot before git or obs-srv inspection (no row locks held across I/O or settle wait).
        async with _db_conn(db) as conn:
            async with self._candidate(conn, cid) as snapshot:
                if snapshot is None:
                    return
                found = snapshot
                row = found["candidate"]
                expected_identity = (row["attempts"], row["revision"], row["confirmed_hash"])

        # Inspection phase: outside any DB transaction and pool connection.
        commit: str | None = None
        failure: WriteFailure | None = None
        unknown = False
        try:
            if _obs(config):
                commit = await _recover_obs_srv(config, settings, found, settle=settle)
            else:
                commit = await asyncio.to_thread(_recover_commit, config, settings, found, repo)
        except WriteFailure as error:
            failure = error
        except Unknown:
            unknown = True
        except subprocess.TimeoutExpired:
            failure = WriteFailure("blocked", "git_timeout")
        except subprocess.CalledProcessError:
            failure = WriteFailure("blocked", "git_failed")
        except (ValueError, OSError):
            failure = WriteFailure("blocked", "vault_problem")

        if unknown:
            # obs-srv cannot be asked now: the candidate stays writing and the next pass asks again.
            return

        # Transaction 2: short reconciliation writeback.
        async with _db_conn(db) as conn:
            async with self._candidate(conn, cid) as latest:
                if latest is None:
                    if commit:
                        from . import vault_commit_attention

                        await vault_commit_attention.record_orphaned_commit(
                            commit=commit, candidate=model.format_id(cid), repo=repo, db=conn)
                        logger.warning(
                            "memory candidate=%s disappeared or left writing during reconcile after commit=%s landed; "
                            "recorded operator attention",
                            model.format_id(cid), commit)
                    return
                latest_row = latest["candidate"]
                if (latest_row["attempts"], latest_row["revision"], latest_row["confirmed_hash"]) != expected_identity:
                    if commit:
                        from . import vault_commit_attention

                        await vault_commit_attention.record_orphaned_commit(
                            commit=commit, candidate=model.format_id(cid), repo=repo, db=conn)
                        logger.warning(
                            "memory candidate=%s changed concurrently during reconcile after commit=%s landed; "
                            "recorded operator attention",
                            model.format_id(cid), commit)
                    return
                if failure is not None:
                    await self._failure(conn, latest_row, failure, repo=repo)
                elif commit:
                    await self._finish(conn, latest_row, commit)
                elif latest_row["attempts"] < 3:
                    await self._move(conn, latest_row["id"], "confirmed", "recover")
                else:
                    await self._failure(conn, latest_row, WriteFailure("blocked", "interrupted"), repo=repo)

    async def cleanup(self) -> None:
        async with self._locked() as context:
            if context is not None:
                db, config, settings, _, repo = context
                if repo is not None and settings is not None:
                    await self._cleanup(db, config, settings, repo)

    async def _cleanup(self, db, config, settings, repo):
        async with _db_conn(db) as conn:
            active = await conn.fetch("SELECT id, attempts FROM memory_candidates WHERE destination = 'vault' "
                                      "AND state IN ('writing', 'blocked')")
        keep = {f"{model.format_id(row['id'])}-a{row['attempts']}" for row in active}
        def clean():
            with _thread_lock(config):
                try:
                    _cleanup(repo, settings, self.runtime_root, keep)
                except (OSError, subprocess.SubprocessError):
                    logger.warning("memory cleanup deferred")
        await asyncio.to_thread(clean)


def _recover_commit(config, settings, found, repo) -> str | None:
    row = found["candidate"]
    with _thread_lock(config):
        changes = validate_changes(config, settings, row["kind"], found["revision"]["changes"])
        if model.content_hash(row["id"], subject(settings, row), changes) != row["confirmed_hash"]:
            raise WriteFailure("blocked", "commit_mismatch")
        log = vault._git(repo, "log", "-500", "--format=%H%x00%B%x00", f"refs/heads/{settings.branch}")
        fields = log.split("\0")
        commit = None
        for at in range(0, len(fields) - 1, 2):
            trailers = _trailers(fields[at + 1])
            if trailers.get("Looper-Candidate") == model.format_id(row["id"]) and trailers.get("Looper-Attempt") == str(row["attempts"]):
                commit = fields[at].strip()
                if trailers != _expected_trailers(row):
                    raise WriteFailure("blocked", "commit_mismatch")
                break
        if commit is None:
            return None
        relative = config.path.relative_to(repo)
        before = {}
        after = {}
        for change in changes:
            path = str(relative / change["path"])
            if path not in before:
                entry = vault._git(repo, "ls-tree", f"{commit}^", "--", path)
                before[path] = _git_bytes(repo, "show", f"{commit}^:{path}") if entry else None
            try:
                after[path] = _apply(change, after.get(path, before[path]))
            except WriteFailure:
                raise WriteFailure("blocked", "commit_mismatch") from None
        changed = {path for path in after if after[path] != before[path]}
        _verify(repo, commit, after, changed, row, settings)
        if vault._git(repo, "rev-parse", "HEAD") != commit:
            raise WriteFailure("blocked", "commit_mismatch")
        for path, data in after.items():
            if _git_bytes(repo, "show", f"HEAD:{path}") != data:
                raise WriteFailure("blocked", "commit_mismatch")
        return commit


def _cleanup(repo, settings, runtime_root, keep):
    root = memory_settings.worktree_root(settings, runtime_root)
    if root is None or memory_settings._worktree_problem(root, repo):
        return
    for record in vault._git(repo, "worktree", "list", "--porcelain").split("\n\n"):
        fields = dict(line.split(" ", 1) for line in record.splitlines() if " " in line)
        branch = fields.get("branch", "").removeprefix("refs/heads/")
        name = branch.removeprefix(_BRANCH_PREFIX)
        if not branch.startswith(_BRANCH_PREFIX) or not _ATTEMPT.fullmatch(name) or name in keep:
            continue
        worktree = Path(fields.get("worktree", "/"))
        expected = root / name / repo.name
        if worktree != expected or model._passes_link(root, str(worktree.relative_to(root))):
            continue
        marker = Path(vault._git(worktree, "rev-parse", "--git-path", "looper-vault-blocked"))
        if not marker.is_absolute():
            marker = worktree / marker
        if marker.exists():
            try:
                vault._git(repo, "merge-base", "--is-ancestor", branch, "HEAD")
            except subprocess.CalledProcessError:
                keep.add(name)
                continue
        _remove(repo, worktree, branch, merged=False)
    vault._git(repo, "worktree", "prune")
    for branch in vault._git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/looper/memory/").splitlines():
        name = branch.removeprefix(_BRANCH_PREFIX)
        if _ATTEMPT.fullmatch(name) and name not in keep:
            try:
                vault._git(repo, "branch", "-D", branch)
            except subprocess.CalledProcessError:
                logger.warning("memory branch cleanup deferred")
