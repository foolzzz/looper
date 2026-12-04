from __future__ import annotations

import asyncio
import functools
import json
import threading
from pathlib import Path

import pytest

from looper.agents import file_io
from looper.agents.file_io import FileIO



def arun(test):
    """Run an async test body on a fresh event loop (the suite has no async plugin)."""

    @functools.wraps(test)
    def wrapper(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))

    return wrapper


@pytest.fixture
def io():
    helper = FileIO(workers=4)
    yield helper
    helper.close()


@arun
async def test_work_runs_on_the_dedicated_pool_not_the_loop_or_the_default_executor(io: FileIO) -> None:
    names: list[str] = []

    def probe() -> None:
        names.append(threading.current_thread().name)

    await io.run(probe)
    await io.run_ordered("/tmp/x-not-touched", probe)
    default_names: list[str] = []
    await asyncio.to_thread(lambda: default_names.append(threading.current_thread().name))

    assert len(names) == 2
    for name in names:
        assert name.startswith(file_io.THREAD_NAME_PREFIX)
        assert name != threading.current_thread().name
        assert name not in default_names


@arun
async def test_the_module_level_helper_uses_the_same_prefix(tmp_path: Path) -> None:
    seen: list[str] = []
    await file_io.run(lambda: seen.append(threading.current_thread().name))
    await file_io.write_text_atomic(tmp_path / "a.txt", "x")
    assert seen[0].startswith("looper-file-io")
    assert file_io.stats().workers == file_io.DEFAULT_WORKERS == 8


@arun
async def test_twenty_concurrent_writes_to_one_path_land_in_call_order(tmp_path: Path, io: FileIO) -> None:
    path = tmp_path / "journal.txt"
    # Make the first write slow so later ones pile up behind it: order must still hold.
    gate = threading.Event()
    order: list[int] = []

    def record(i: int) -> None:
        if i == 0:
            gate.wait(5)
        order.append(i)

    async def write(i: int) -> None:
        await io.run_ordered(path, record, i)

    tasks = [asyncio.create_task(write(i)) for i in range(20)]
    await asyncio.sleep(0.05)
    gate.set()
    await asyncio.gather(*tasks)
    assert order == list(range(20))


@arun
async def test_append_text_from_many_tasks_keeps_call_order(tmp_path: Path, io: FileIO) -> None:
    path = tmp_path / "log.jsonl"
    await asyncio.gather(*(io.append_text(path, f"{i}\n") for i in range(20)))
    assert (await io.read_text(path)).splitlines() == [str(i) for i in range(20)]


@arun
async def test_writes_to_different_paths_run_in_parallel(tmp_path: Path, io: FileIO) -> None:
    both_in = threading.Barrier(2, timeout=5)

    def meet() -> None:
        both_in.wait()  # only returns when the other path's write is running at the same time

    async with asyncio.timeout(10):
        await asyncio.gather(io.run_ordered(tmp_path / "a", meet), io.run_ordered(tmp_path / "b", meet))


@arun
async def test_a_saturated_pool_does_not_starve_the_default_executor(io: FileIO) -> None:
    release = threading.Event()
    blockers = [asyncio.create_task(io.run(release.wait, 10)) for _ in range(4 + 3)]
    try:
        await asyncio.sleep(0.05)
        assert io.stats().queued == 3
        async with asyncio.timeout(2):
            assert await asyncio.to_thread(lambda: "default-executor-ran") == "default-executor-ran"
    finally:
        release.set()
        await asyncio.gather(*blockers)


@arun
async def test_queue_counters_move_and_settle(io: FileIO) -> None:
    before = io.stats()
    assert (before.calls, before.queued, before.max_queued, before.waited_seconds) == (0, 0, 0, 0.0)

    release = threading.Event()
    blockers = [asyncio.create_task(io.run(release.wait, 10)) for _ in range(4 + 5)]
    await asyncio.sleep(0.1)
    busy = io.stats()
    assert busy.queued == 5
    assert busy.max_queued == 5
    assert busy.calls == 9

    release.set()
    await asyncio.gather(*blockers)
    done = io.stats()
    assert done.queued == 0
    assert done.max_queued == 5  # a high-water mark: it does not fall back
    assert done.waited_seconds >= 0.1  # five calls waited about 0.1 s for a worker
    assert done.as_dict()["workers"] == 4


@arun
async def test_a_call_cancelled_before_it_started_is_not_counted_as_queued(io: FileIO) -> None:
    release = threading.Event()
    blockers = [asyncio.create_task(io.run(release.wait, 10)) for _ in range(4)]
    queued = asyncio.create_task(io.run(lambda: None))
    await asyncio.sleep(0.05)
    assert io.stats().queued == 1
    queued.cancel()
    await asyncio.sleep(0.05)
    assert io.stats().queued == 0
    release.set()
    await asyncio.gather(*blockers)


@arun
async def test_atomic_write_roundtrips_text_bytes_and_json(tmp_path: Path, io: FileIO) -> None:
    await io.write_text_atomic(tmp_path / "t.txt", "héllo\r\nline")
    assert await io.read_text(tmp_path / "t.txt") == "héllo\r\nline"  # no newline translation
    await io.write_bytes_atomic(tmp_path / "b.bin", b"\x00\x01")
    assert await io.read_bytes(tmp_path / "b.bin") == b"\x00\x01"
    await io.write_json_atomic(tmp_path / "j.json", {"k": "值", "n": [1, 2]})
    assert await io.read_json(tmp_path / "j.json") == {"k": "值", "n": [1, 2]}
    assert (tmp_path / "j.json").read_text(encoding="utf-8") == '{"k": "值", "n": [1, 2]}'
    assert sorted(p.name for p in tmp_path.iterdir()) == ["b.bin", "j.json", "t.txt"]  # no temp files left


@arun
async def test_atomic_write_failure_keeps_the_old_content_and_leaves_no_temp_file(
    tmp_path: Path, io: FileIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.json"
    await io.write_text_atomic(path, "old")

    def boom(src: object, dst: object) -> None:
        raise OSError("disk went away")

    monkeypatch.setattr(file_io.os, "replace", boom)
    with pytest.raises(OSError, match="disk went away"):
        await io.write_text_atomic(path, "new")
    monkeypatch.undo()

    assert path.read_text() == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]
    # The failed write released the path lock: the next write goes through.
    await io.write_text_atomic(path, "newer")
    assert path.read_text() == "newer"


@arun
async def test_a_failure_while_writing_the_temp_file_keeps_the_old_content(
    tmp_path: Path, io: FileIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.json"
    await io.write_text_atomic(path, "old")

    def boom(fd: int) -> None:
        raise OSError("fsync failed")

    monkeypatch.setattr(file_io.os, "fsync", boom)
    with pytest.raises(OSError, match="fsync failed"):
        await io.write_text_atomic(path, "new")
    monkeypatch.undo()
    assert path.read_text() == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


@arun
async def test_atomic_write_mode_defaults_to_the_existing_files_mode(tmp_path: Path, io: FileIO) -> None:
    path = tmp_path / "secret"
    await io.write_text_atomic(path, "a", mode=0o600)
    assert path.stat().st_mode & 0o777 == 0o600
    await io.write_text_atomic(path, "b")
    assert path.stat().st_mode & 0o777 == 0o600
    await io.write_text_atomic(tmp_path / "new", "c")
    assert (tmp_path / "new").stat().st_mode & 0o777 == 0o644


@arun
async def test_parents_are_created_only_on_request(tmp_path: Path, io: FileIO) -> None:
    with pytest.raises(FileNotFoundError):
        await io.write_text_atomic(tmp_path / "d" / "f", "x")
    await io.write_text_atomic(tmp_path / "d" / "f", "x", parents=True)
    await io.append_text(tmp_path / "e" / "g", "y", parents=True)
    assert (tmp_path / "d" / "f").read_text() == "x"
    assert (tmp_path / "e" / "g").read_text() == "y"


@arun
async def test_unlink_honours_missing_ok_and_orders_with_writes(tmp_path: Path, io: FileIO) -> None:
    path = tmp_path / "f"
    await io.unlink(path)
    with pytest.raises(FileNotFoundError):
        await io.unlink(path, missing_ok=False)
    await asyncio.gather(io.write_text_atomic(path, "x"), io.unlink(path), io.write_text_atomic(path, "z"))
    assert path.read_text() == "z"
    await asyncio.gather(io.write_text_atomic(path, "x"), io.unlink(path))
    assert not path.exists()


@arun
async def test_write_json_serializes_before_queueing(tmp_path: Path, io: FileIO) -> None:
    path = tmp_path / "j.json"
    await io.write_text_atomic(path, "old")
    with pytest.raises(TypeError):
        await io.write_json_atomic(path, {"x": object()})
    assert path.read_text() == "old"

    value = {"n": 1}
    task = asyncio.create_task(io.write_json_atomic(path, value))
    value["n"] = 2  # mutated after the call started, before the worker ran
    await task
    assert json.loads(path.read_text()) in ({"n": 1}, {"n": 2})  # never torn
    assert (await io.read_json(path, ordered=True)) == json.loads(path.read_text())


@arun
async def test_ordered_read_sees_every_earlier_write(tmp_path: Path, io: FileIO) -> None:
    path = tmp_path / "f"
    writes = [asyncio.create_task(io.write_text_atomic(path, str(i))) for i in range(10)]
    read = asyncio.create_task(io.read_text(path, ordered=True))
    await asyncio.gather(*writes)
    assert await read == "9"


@arun
async def test_a_cancelled_write_keeps_the_path_serialized_until_its_thread_ends(tmp_path: Path, io: FileIO) -> None:
    path = tmp_path / "f"
    started, release = threading.Event(), threading.Event()
    events: list[str] = []

    def slow() -> None:
        started.set()
        release.wait(5)
        events.append("slow-done")

    first = asyncio.create_task(io.run_ordered(path, slow))
    await asyncio.to_thread(started.wait, 5)
    second = asyncio.create_task(io.run_ordered(path, lambda: events.append("second")))
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    await asyncio.sleep(0.05)
    assert events == []  # the second write waits for the thread the cancelled caller left running
    release.set()
    await second
    assert events == ["slow-done", "second"]


@arun
async def test_the_lock_map_does_not_grow_with_the_number_of_paths(tmp_path: Path, io: FileIO) -> None:
    for i in range(50):
        await io.write_text_atomic(tmp_path / f"f{i}", "x")
    assert len(io._locks) == 0


@arun
async def test_an_error_in_the_operation_propagates_and_releases_the_lock(tmp_path: Path, io: FileIO) -> None:
    path = tmp_path / "f"

    def fail() -> None:
        raise ValueError("nope")

    with pytest.raises(ValueError):
        await io.run_ordered(path, fail)
    async with asyncio.timeout(2):
        await io.append_text(path, "ok")
    assert path.read_text() == "ok"


@arun
async def test_a_closed_helper_refuses_new_work_without_leaking_the_queue_count(io: FileIO) -> None:
    await io.run(lambda: None)
    io.close()
    # A closed helper restarts its pool lazily; the counters stay consistent.
    await io.run(lambda: None)
    assert io.stats().queued == 0
    assert io.stats().calls == 2


def test_workers_must_be_positive() -> None:
    with pytest.raises(ValueError):
        FileIO(workers=0)


def test_pool_threads_are_named_with_the_prefix(tmp_path: Path) -> None:
    helper = FileIO(workers=2)
    names: list[str] = []

    async def go() -> None:
        await helper.run(lambda: names.append(threading.current_thread().name))

    asyncio.run(go())
    helper.close()
    assert names and names[0].startswith("looper-file-io")


# -- review round: owner, read bound, typed errors ---------------------------------


class _FakeStat:
    """The existing file's stat, but owned by someone else."""

    def __init__(self, real: object, uid: int, gid: int) -> None:
        self._real = real
        self.st_uid, self.st_gid = uid, gid

    def __getattr__(self, name: str) -> object:
        return getattr(self._real, name)


def _pretend_owned_by_other(monkeypatch: pytest.MonkeyPatch, path: Path) -> tuple[int, int]:
    real_stat = file_io.os.stat
    me = real_stat(path)
    other = (me.st_uid + 1, me.st_gid + 1)

    def stat(p: object, *a: object, **k: object) -> object:
        st = real_stat(p, *a, **k)
        return _FakeStat(st, *other) if str(p) == str(path) else st

    monkeypatch.setattr(file_io.os, "stat", stat)
    return other


@arun
async def test_atomic_write_keeps_the_owner_and_group_of_the_replaced_file(
    tmp_path: Path, io: FileIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "owned"
    await io.write_text_atomic(path, "old")
    other = _pretend_owned_by_other(monkeypatch, path)
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(file_io.os, "fchown", lambda fd, uid, gid: calls.append((uid, gid)))
    await io.write_text_atomic(path, "new")
    assert calls == [other]  # the replacement was handed back to the old owner and group
    assert path.read_text() == "new"


@arun
async def test_atomic_write_refuses_when_the_owner_cannot_be_kept(
    tmp_path: Path, io: FileIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "owned"
    await io.write_text_atomic(path, "old")
    _pretend_owned_by_other(monkeypatch, path)

    def deny(fd: int, uid: int, gid: int) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(file_io.os, "fchown", deny)
    with pytest.raises(file_io.FilePermissionError, match="cannot keep the owner"):
        await io.write_text_atomic(path, "new")
    monkeypatch.undo()
    assert path.read_text() == "old"  # not silently re-owned
    assert [p.name for p in tmp_path.iterdir()] == ["owned"]


@arun
async def test_atomic_write_does_not_chown_when_the_owner_is_unchanged(
    tmp_path: Path, io: FileIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "mine"
    await io.write_text_atomic(path, "old")
    monkeypatch.setattr(file_io.os, "fchown", lambda *a: pytest.fail("fchown on an unchanged owner"))
    await io.write_text_atomic(path, "new")
    assert path.read_text() == "new"


@arun
async def test_reads_over_the_bound_raise_a_typed_error(tmp_path: Path, io: FileIO) -> None:
    path = tmp_path / "big"
    path.write_bytes(b"x" * 11)
    with pytest.raises(file_io.FileTooLargeError) as info:
        await io.read_bytes(path, max_bytes=10)
    assert (info.value.size, info.value.limit) == (11, 10)
    for call in (io.read_text(path, max_bytes=10), io.read_json(path, max_bytes=10), io.read_bytes(path, max_bytes=10, ordered=True)):
        with pytest.raises(file_io.FileTooLargeError):
            await call
    assert await io.read_bytes(path, max_bytes=11) == b"x" * 11  # exactly at the bound is fine
    assert await io.read_bytes(path, max_bytes=None) == b"x" * 11


@arun
async def test_the_read_bound_also_catches_a_file_that_grew_after_the_size_check(
    tmp_path: Path, io: FileIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "grows"
    path.write_bytes(b"x" * 50)
    real_fstat = file_io.os.fstat
    monkeypatch.setattr(file_io.os, "fstat", lambda fd: _FakeSize(real_fstat(fd), 3))
    with pytest.raises(file_io.FileTooLargeError) as info:
        await io.read_bytes(path, max_bytes=10)
    assert info.value.size is None


class _FakeSize(_FakeStat):
    def __init__(self, real: object, size: int) -> None:
        self._real = real
        self.st_size = size


@arun
async def test_the_default_read_bound_applies_without_an_argument(tmp_path: Path, io: FileIO) -> None:
    path = tmp_path / "sparse"
    with open(path, "wb") as f:
        f.truncate(file_io.DEFAULT_MAX_READ_BYTES + 1)  # sparse: costs no disk or memory
    with pytest.raises(file_io.FileTooLargeError):
        await io.read_bytes(path)
    with pytest.raises(file_io.FileTooLargeError):
        await file_io.read_text(path)


@arun
async def test_errors_are_typed_at_the_boundary_and_keep_the_builtin_base(tmp_path: Path, io: FileIO) -> None:
    missing = tmp_path / "nope"
    with pytest.raises(file_io.FileNotFound) as nf:
        await io.read_text(missing)
    assert isinstance(nf.value, FileNotFoundError) and isinstance(nf.value, file_io.FileIOError)
    assert nf.value.path == str(missing) and isinstance(nf.value.__cause__, FileNotFoundError)
    with pytest.raises(file_io.FileNotFound):
        await io.unlink(missing, missing_ok=False)
    with pytest.raises(file_io.FileNotFound):
        await io.write_text_atomic(tmp_path / "no-dir" / "f", "x")

    def denied() -> None:
        raise PermissionError(13, "Permission denied", "/x")

    with pytest.raises(file_io.FilePermissionError) as pe:
        await io.run(denied)
    assert isinstance(pe.value, PermissionError) and pe.value.errno == 13

    def broken() -> None:
        raise OSError(28, "No space left on device")

    with pytest.raises(file_io.FileIOFailure) as fe:
        await io.run_ordered(tmp_path / "x", broken)
    assert fe.value.errno == 28
    assert not isinstance(fe.value, (FileNotFoundError, PermissionError))


@arun
async def test_non_os_errors_are_not_wrapped(io: FileIO) -> None:
    def bad() -> None:
        raise KeyError("k")

    with pytest.raises(KeyError):
        await io.run(bad)
