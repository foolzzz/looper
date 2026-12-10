"""Disposable tree snapshots for explorers whose runtime only restricts tools.

A private index captures the working tree without changing the spawner's index,
branch or stash. The checkout has no repository administration or branch.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from looper.agents import git_safe


class CheckoutError(RuntimeError):
    """The explorer cannot be isolated from its spawner's checkout."""


@dataclass(frozen=True)
class Checkout:
    repo: Path
    root: Path
    cwd: Path


_MAX_SYMLINK_DEPTH = 40


def _git(directory: Path, *args: str, env: dict[str, str] | None = None, strip: bool = True) -> str:
    try:
        result = git_safe.run(directory, *args, capture_output=True, text=True, check=True, timeout=30,
                              extra_env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CheckoutError('cannot create explorer checkout') from exc
    return result.stdout.strip() if strip else result.stdout


def _validate_staged_symlinks(repo: Path, entries: list[str], *, env: dict[str, str]) -> list[str]:
    """Allow relative symlinks whose resolved target stays strictly inside the checkout root."""
    symlinks: dict[str, str] = {}
    for entry in entries:
        if not entry.startswith('120000 '):
            continue
        meta, sep, rel_path = entry.partition('\t')
        parts = meta.split()
        if not sep or not rel_path or len(parts) < 2:
            raise CheckoutError('explorer snapshots cannot contain symbolic links outside the repository')
        symlinks[rel_path] = _git(repo, 'cat-file', 'blob', parts[1], env=env, strip=False)
    if not symlinks:
        return []

    def resolve_inside(base_parts: list[str], link_target: str, depth: int) -> list[str]:
        if depth > _MAX_SYMLINK_DEPTH:
            raise CheckoutError('explorer snapshots cannot contain symbolic links with cycles')
        if not link_target or '\x00' in link_target or link_target.startswith('/') or os.path.isabs(link_target):
            raise CheckoutError('explorer snapshots cannot contain symbolic links outside the repository')
        stack = list(base_parts)
        for part in link_target.split('/'):
            if part in ('', '.'):
                continue
            if part == '..':
                if not stack:
                    raise CheckoutError('explorer snapshots cannot contain symbolic links outside the repository')
                stack.pop()
                continue
            stack.append(part)
            candidate = '/'.join(stack)
            if candidate in symlinks:
                stack = resolve_inside(stack[:-1], symlinks[candidate], depth + 1)
        if stack and stack[0] == '.git':
            raise CheckoutError('explorer snapshots cannot contain symbolic links into repository metadata')
        return stack

    for rel_path, link_target in symlinks.items():
        parent_parts = [part for part in rel_path.split('/')[:-1] if part]
        resolve_inside(parent_parts, link_target, 0)
    return list(symlinks)


def prepare(work_dir: Path, target: Path) -> Checkout:
    """Snapshot committed and dirty content at ``target``; refuse outside git.

    Run this blocking filesystem operation in a thread from an async caller.
    The caller owns the target and must remove it on every terminal outcome.
    """
    work_dir, target = work_dir.resolve(), target.absolute()
    repo = repository(work_dir)
    relative = work_dir.relative_to(repo)
    target.mkdir(parents=True, exist_ok=False)
    checkout = Checkout(repo, target, target / relative)
    try:
        with tempfile.TemporaryDirectory(prefix='looper-explorer-index-') as directory:
            env = {'GIT_INDEX_FILE': str(Path(directory) / 'index')}
            # An empty tree also supports an initialized repository with no commit.
            try:
                _git(repo, 'read-tree', 'HEAD', env=env)
            except CheckoutError:
                _git(repo, 'read-tree', '--empty', env=env)
            _git(repo, 'add', '-A', '--', '.', env=env)
            # Inspect the staged snapshot before extraction; allow only internal
            # relative symlinks that cannot escape the isolated checkout root.
            entries = _git(repo, 'ls-files', '--stage', '-z', env=env, strip=False).split('\0')
            symlink_paths = _validate_staged_symlinks(repo, entries, env=env)
            tree = _git(repo, 'write-tree', env=env)
            _git(repo, 'read-tree', tree, env=env)
            _git(repo, 'checkout-index', '--all', f'--prefix={target}{os.sep}', env=env)
            if symlink_paths:
                resolved_target = target.resolve()
                for rel_path in symlink_paths:
                    if not (target / rel_path).resolve(strict=False).is_relative_to(resolved_target):
                        raise CheckoutError('explorer snapshots cannot contain symbolic links outside the repository')
        return checkout
    except BaseException:
        remove(checkout)
        raise


def remove(checkout: Checkout) -> None:
    """Remove a complete or partial snapshot; repeated cleanup is harmless."""
    if checkout.root.exists():
        shutil.rmtree(checkout.root)


def repository(work_dir: Path) -> Path:
    """Resolve the source repository or refuse isolation outside git."""
    return Path(_git(work_dir.resolve(), 'rev-parse', '--show-toplevel')).resolve()


def remove_abandoned(root: Path, *, keep: Iterable[str] = ()) -> None:
    """Reclaim snapshots after recovery has identified active or kept spawns."""
    if not root.exists():
        return
    kept = set(keep)
    for directory in root.iterdir():
        if directory.name in kept:
            continue
        if directory.is_symlink():
            directory.unlink()
        elif directory.is_dir():
            shutil.rmtree(directory)
