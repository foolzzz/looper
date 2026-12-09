"""Explorer snapshots preserve the spawning checkout, including its dirty files."""
from pathlib import Path
import subprocess

import pytest

from looper.agents import git_jail
from looper.agents.explorer_checkout import CheckoutError, prepare, remove


@pytest.fixture(autouse=True)
def _runtime_root(tmp_path):
    git_jail.add_workspace_root(tmp_path)  # as the spawner does: snapshots are made under its runtime root


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True).stdout


def test_snapshot_includes_staged_unstaged_untracked_and_deletions(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init')
    git(repo, 'config', 'user.email', 'test@example.invalid')
    git(repo, 'config', 'user.name', 'Test')
    (repo / 'module').mkdir()
    for name in ('edited', 'deleted', 'staged'):
        (repo / 'module' / name).write_text('committed')
    git(repo, 'add', 'module')
    git(repo, 'commit', '-m', 'baseline')
    (repo / 'module/staged').write_text('staged')
    git(repo, 'add', 'module/staged')
    (repo / 'module/staged').write_text('unstaged after stage')
    (repo / 'module/edited').write_text('dirty')
    (repo / 'module/deleted').unlink()
    (repo / 'module/untracked').write_text('new')
    branch, status = git(repo, 'symbolic-ref', 'HEAD'), git(repo, 'status', '--porcelain=v1')
    index = (repo / '.git/index').read_bytes()
    checkout = prepare(repo / 'module', tmp_path / '.local/explorers/spawn')
    try:
        assert checkout.cwd == checkout.root / 'module'
        assert (checkout.cwd / 'edited').read_text() == 'dirty'
        assert (checkout.cwd / 'staged').read_text() == 'unstaged after stage'
        assert (checkout.cwd / 'untracked').read_text() == 'new'
        assert not (checkout.cwd / 'deleted').exists()
        assert (repo / '.git/index').read_bytes() == index
        assert git(repo, 'symbolic-ref', 'HEAD') == branch
        assert git(repo, 'status', '--porcelain=v1') == status
        (checkout.cwd / 'edited').write_text('isolated')
        assert (repo / 'module/edited').read_text() == 'dirty'
    finally:
        remove(checkout)
    assert not checkout.root.exists()


def test_non_repository_refused_and_failure_leaves_no_checkout(tmp_path):
    target = tmp_path / '.local/explorers/spawn'
    with pytest.raises(CheckoutError):
        prepare(tmp_path, target)
    assert not target.exists()


@pytest.mark.parametrize('tracked,target_kind', [
    (True, 'file'), (False, 'directory'), (False, 'missing'),
])
def test_snapshot_refuses_symlinks_without_changing_source(tmp_path, tracked, target_kind):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init')
    (repo / 'ordinary').write_text('source')
    git(repo, 'add', 'ordinary')
    outside = tmp_path / 'outside'
    if target_kind == 'file':
        outside.write_text('private')
    elif target_kind == 'directory':
        outside.mkdir()
        (outside / 'private').write_text('private')
    link = repo / 'link\nwith-newline'
    link.symlink_to(outside, target_is_directory=target_kind == 'directory')
    if tracked:
        git(repo, 'add', '--', link.name)
    status = git(repo, 'status', '--porcelain=v1')
    index = (repo / '.git/index').read_bytes()
    target = tmp_path / '.local/explorers/spawn'
    with pytest.raises(CheckoutError, match='symbolic links'):
        prepare(repo, target)
    assert not target.exists()
    assert link.is_symlink() and link.readlink() == outside
    assert (repo / '.git/index').read_bytes() == index
    assert git(repo, 'status', '--porcelain=v1') == status


def test_snapshot_failure_cleans_partial_target(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init')
    from looper.agents import explorer_checkout
    original = explorer_checkout._git
    def fail_checkout(directory, *args, **kwargs):
        if args[0] == 'checkout-index':
            raise CheckoutError('snapshot failed')
        return original(directory, *args, **kwargs)
    monkeypatch.setattr(explorer_checkout, '_git', fail_checkout)
    target = tmp_path / '.local/explorers/spawn'
    with pytest.raises(CheckoutError):
        prepare(repo, target)
    assert not target.exists()


def test_recovery_cleanup_preserves_kept_spawns(tmp_path):
    from looper.agents.explorer_checkout import remove_abandoned
    root = tmp_path / 'explorers'
    for name in ('done', 'kept'):
        (root / name).mkdir(parents=True)
        (root / name / 'file').write_text(name)
    remove_abandoned(root, keep={'kept'})
    assert not (root / 'done').exists()
    assert (root / 'kept/file').read_text() == 'kept'


def test_snapshot_allows_internal_relative_symlinks_and_keeps_isolation(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init')
    git(repo, 'config', 'user.email', 'test@example.invalid')
    git(repo, 'config', 'user.name', 'Test')
    (repo / 'module').mkdir()
    (repo / 'docs').mkdir()
    (repo / 'module/data.txt').write_text('original')
    (repo / 'module/same_dir_link').symlink_to('data.txt')
    (repo / 'docs/parent_link').symlink_to('../module/data.txt')
    (repo / 'docs/dir_link').symlink_to('../module', target_is_directory=True)
    (repo / 'docs/dangling_internal').symlink_to('../module/future.txt')
    git(repo, 'add', 'module/data.txt', 'module/same_dir_link')
    git(repo, 'commit', '-m', 'baseline')
    checkout = prepare(repo, tmp_path / '.local/explorers/internal-links')
    try:
        assert (checkout.root / 'module/same_dir_link').is_symlink()
        assert (checkout.root / 'docs/parent_link').is_symlink()
        assert (checkout.root / 'docs/parent_link').read_text() == 'original'
        assert (checkout.root / 'docs/dir_link/data.txt').read_text() == 'original'
        assert (checkout.root / 'docs/dangling_internal').is_symlink()
        (checkout.root / 'module/data.txt').write_text('isolated')
        assert (checkout.root / 'docs/parent_link').read_text() == 'isolated'
        assert (repo / 'module/data.txt').read_text() == 'original'
    finally:
        remove(checkout)
    assert not checkout.root.exists()


@pytest.mark.parametrize('case', [
    'relative_escape', 'root_escape', 'absolute_inside', 'chained_escape', 'cycle', 'git_metadata',
])
def test_snapshot_refuses_escaping_chained_and_absolute_symlinks(tmp_path, case):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init')
    (repo / 'ordinary').write_text('source')
    (repo / 'sub').mkdir()
    outside = tmp_path / 'outside'
    outside.write_text('secret')
    if case == 'relative_escape':
        (repo / 'sub/escape').symlink_to('../../outside')
    elif case == 'root_escape':
        (repo / 'escape').symlink_to('../outside')
    elif case == 'absolute_inside':
        (repo / 'abs_in').symlink_to((repo / 'ordinary').resolve())
    elif case == 'chained_escape':
        (repo / 'sub/to_root').symlink_to('..', target_is_directory=True)
        (repo / 'sub/escape').symlink_to('to_root/..')
    elif case == 'cycle':
        (repo / 'a').symlink_to('b')
        (repo / 'b').symlink_to('a')
    elif case == 'git_metadata':
        (repo / 'sub/gitlink').symlink_to('../.git/HEAD')
    target = tmp_path / '.local/explorers/refused'
    with pytest.raises(CheckoutError, match='symbolic links'):
        prepare(repo, target)
    assert not target.exists()
