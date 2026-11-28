"""The private temporary directory of a direct launch: the length guard, ownership and mode, and removal."""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest

from looper.agents import task_manager_tmpdir as tmpdir


def _root_bytes(base: str) -> int:
    uid = os.getuid()
    return len(f"{base}/lpr-{uid}/{'0' * 6}/claude-{uid}".encode())


@pytest.fixture
def base(monkeypatch):
    """A scratch base for the ownership, mode and removal tests. Any base is longer than ``/tmp``, so with a long user
    id its root passes the real limit; the length guard is lifted here and tested on its own below."""
    monkeypatch.setattr(tmpdir, "MAX_ROOT_BYTES", 1024)
    path = tempfile.mkdtemp(prefix="lt-", dir="/tmp")
    try:
        yield path
    finally:
        shutil.rmtree(path)


def _mode(path) -> int:
    return os.lstat(path).st_mode & 0o7777


def test_create_makes_two_private_levels_and_a_new_directory_each_time(base):
    old = os.umask(0o277)
    try:
        first, second = tmpdir.create(base=base), tmpdir.create(base=base)
    finally:
        os.umask(old)
    parent = Path(base) / f"lpr-{os.getuid()}"
    assert first.path != second.path and Path(first.path).parent == parent
    assert [_mode(path) for path in (parent, first.path, second.path)] == [0o700] * 3
    assert first.write_root == f"{os.path.realpath(first.path)}/claude-{os.getuid()}/"
    first.remove()
    second.remove()


def test_the_default_location_is_used_exactly_when_it_is_within_the_limit():
    assert tmpdir.MAX_ROOT_BYTES == 44
    made = tmpdir.create()
    try:
        assert len(f"{made.path}/claude-{os.getuid()}".encode()) == _root_bytes(tmpdir.BASE)
    finally:
        made.remove()


def test_the_longest_user_id_fits_the_default_location(monkeypatch):
    uid = 2**32 - 2  # ten digits
    # The directory this process makes is not that user's; ownership is tested below.
    monkeypatch.setattr(tmpdir, "_own_private", lambda fd, path, uid: os.fstat(fd))
    parent = Path(tmpdir.BASE) / f"lpr-{uid}"
    made = tmpdir.create(uid=uid)
    try:
        assert len(f"{made.path}/claude-{uid}".encode()) == 44
    finally:
        made.remove()
        parent.chmod(0o700)
        parent.rmdir()


def test_a_root_too_long_for_this_user_is_refused():
    base = "/tmp/" + "x" * max(1, 45 - _root_bytes("/tmp/"))
    assert _root_bytes(base) > 44
    with pytest.raises(tmpdir.Unusable, match="longer than 44 bytes"):
        tmpdir.create(base=base)


def test_a_root_of_exactly_the_limit_is_used_and_one_byte_more_is_refused_before_anything_is_made(base, monkeypatch):
    monkeypatch.setattr(tmpdir, "MAX_ROOT_BYTES", _root_bytes(base) - 1)
    with pytest.raises(tmpdir.Unusable, match="longer than"):
        tmpdir.create(base=base)
    assert os.listdir(base) == []
    monkeypatch.setattr(tmpdir, "MAX_ROOT_BYTES", _root_bytes(base))
    tmpdir.create(base=base).remove()


@pytest.mark.parametrize("mode", [0o755, 0o770, 0o600])
def test_a_parent_with_another_mode_is_refused_and_not_repaired(base, mode):
    parent = Path(base) / f"lpr-{os.getuid()}"
    parent.mkdir()
    parent.chmod(mode)
    try:
        with pytest.raises(tmpdir.Unusable):
            tmpdir.create(base=base)
        assert _mode(parent) == mode
    finally:
        parent.chmod(0o700)
    assert os.listdir(parent) == []


def test_a_parent_owned_by_another_user_is_refused(base):
    other = os.getuid() + 1  # the directory this process makes is not that user's
    parent = Path(base) / f"lpr-{other}"
    parent.mkdir(mode=0o700)
    with pytest.raises(tmpdir.Unusable, match="owned by user"):
        tmpdir.create(uid=other, base=base)
    assert os.listdir(parent) == []


@pytest.mark.parametrize("kind", ["symlink", "file"])
def test_a_parent_that_is_a_link_or_a_file_is_refused(base, kind):
    parent = Path(base) / f"lpr-{os.getuid()}"
    target = Path(base) / "elsewhere"
    target.mkdir(mode=0o700)
    if kind == "symlink":
        parent.symlink_to(target)
    else:
        parent.write_text("")
    with pytest.raises(tmpdir.Unusable):
        tmpdir.create(base=base)
    assert os.listdir(target) == []


def test_an_existing_entry_is_never_adopted(base, monkeypatch):
    monkeypatch.setattr(tmpdir.secrets, "token_hex", lambda n: "0" * 6)
    first = tmpdir.create(base=base)
    with pytest.raises(tmpdir.Unusable, match="FileExistsError"):
        tmpdir.create(base=base)
    assert os.path.isdir(first.path)
    first.remove()


def test_a_name_collision_is_retried_with_another_name(base, monkeypatch):
    names = iter(["0" * 6, "0" * 6, "1" * 6])
    monkeypatch.setattr(tmpdir.secrets, "token_hex", lambda n: next(names))
    first, second = tmpdir.create(base=base), tmpdir.create(base=base)
    assert [Path(made.path).name for made in (first, second)] == ["0" * 6, "1" * 6]
    first.remove()
    second.remove()


def test_remove_deletes_the_directory_without_following_links_out_of_it(base):
    outside = Path(base) / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    made = tmpdir.create(base=base)
    inner = Path(made.path) / "claude-x"
    inner.mkdir()
    (inner / "link").symlink_to(outside)
    made.remove()
    made.remove()  # twice is harmless
    assert not os.path.exists(made.path) and (outside / "keep").read_text() == "keep"


def test_remove_leaves_a_directory_that_replaced_the_one_it_made(base):
    made = tmpdir.create(base=base)
    os.rename(made.path, f"{made.path}-moved")
    os.mkdir(made.path)
    (Path(made.path) / "other").write_text("other")
    made.remove()
    assert (Path(made.path) / "other").exists()
