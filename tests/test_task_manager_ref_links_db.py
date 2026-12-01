"""A direct session's turn and the links in its repository's git directory: refused before and after it runs, or,
for the three warned layouts, run with a warning."""
from __future__ import annotations

import shlex
import subprocess

import pytest

from looper.agents import attention, task_manager_refs as refs, task_manager_safety
from looper.agents.tiers import task_manager as tm
from looper.db import task_manager_refs as store
from tests.db_support import run_db
from tests.task_manager_support import Sink, submit_and_wait
from tests.test_task_manager_refs_db import events_of, make_task, native  # noqa: F401  (fixture)

MARKER = "OUTSIDE_MARKER_91ab"
PATH = ".git/refs/heads/x"  # linked to a directory: still refused


def outside_directory(tmp_path):
    target = tmp_path / MARKER
    target.mkdir()
    (target / MARKER).write_text(MARKER + "\n")
    return target


def _no_outside_text(sink, tmp_path):
    said = repr(sink.finals) + repr(sink.events)
    assert MARKER not in said and str(tmp_path / MARKER) not in said


async def _needs_you(db, task_id):
    items, total = await attention._task_manager_refs(None)
    item, = items
    assert total == 1 and item["href"] == f"#tasks/{task_id}"
    assert item["facts"] == {"refs": [PATH], "count": 1, "reason": "ref_symlink"}
    assert "符号链接" in item["title"]
    line = attention._line("task_manager_refs", item, item["since"])
    assert PATH in line and "符号链接" in line and MARKER not in line + repr(item)
    return item


def test_a_link_present_before_a_turn_refuses_it_and_needs_you_once(monkeypatch, tmp_path, native):
    task_manager_safety.refusal_counts.clear()

    async def check(db):
        task_id, directory = await make_task(native, db, tmp_path)
        (directory / ".git" / "refs" / "heads" / "x").symlink_to(outside_directory(tmp_path))
        pool = tm.TaskManagerPool(tmp_path / "runtime", native.executable, max_resident=lambda: 1)
        try:
            for number in (1, 2):
                sink = Sink()
                result = await pool.submit(task_id, "reply", message_id=f"m{number}", sink=sink)
                assert result.state == "refused" and result.reason is tm.RefuseReason.REF_SYMLINK
                await sink.done()
                (text, outcome), = sink.finals
                assert outcome == "refused" and PATH in text
                assert events_of(sink, "refused") == [{"reason": tm.RefuseReason.REF_SYMLINK}]
                _no_outside_text(sink, tmp_path)
            assert native.records("launch") == [] and native.records("input") == []
            assert await db.fetchval("SELECT count(*) FROM task_manager_ref_reports") == 1
            assert sum(count for key, count in task_manager_safety.refusal_counts.items()
                       if key[0] == "ref_symlink") == 2
            item = await _needs_you(db, task_id)
            # Resolved while the link is still there: the next refusal lists it again.
            await store.resolve_report(int(item["key"].split(":")[1]), "operator")
            sink = Sink()
            await pool.submit(task_id, "reply", message_id="m3", sink=sink)
            await sink.done()
            await _needs_you(db, task_id)
            (directory / ".git" / "refs" / "heads" / "x").unlink()
            after = await submit_and_wait(pool, task_id, "reply", message_id="m4")
            assert after.finals == [("onetwo", "success")]
        finally:
            await pool.shutdown()
    run_db(check, monkeypatch, timeout=90)


def test_a_link_made_by_a_turn_refuses_it_when_it_ends(monkeypatch, tmp_path, native):
    async def check(db):
        task_id, directory = await make_task(native, db, tmp_path)
        target = outside_directory(tmp_path)
        pool = tm.TaskManagerPool(tmp_path / "runtime", native.executable, max_resident=lambda: 1)
        try:
            sink = await submit_and_wait(pool, task_id, f"sh:ln -s {shlex.quote(str(target))} {PATH}", message_id="m1")
            (text, outcome), = sink.finals
            assert outcome == "refused" and text.startswith("onetwo") and PATH in text
            assert events_of(sink, "refused") == [{"reason": tm.RefuseReason.REF_SYMLINK}]
            assert not events_of(sink, "turn_summary") and not events_of(sink, "ref_report")
            assert not [p for p in events_of(sink, "sandbox_notice") if p["notice"] == "refs_unreadable"]
            _no_outside_text(sink, tmp_path)
            await _needs_you(db, task_id)
            assert await db.fetchval("SELECT message_id FROM task_manager_ref_reports") == "m1"
        finally:
            await pool.shutdown()
    run_db(check, monkeypatch, timeout=90)


def test_a_link_made_between_the_preparation_and_the_snapshot_is_the_same_refusal(monkeypatch, tmp_path, native):
    async def check(db):
        task_id, directory = await make_task(native, db, tmp_path)
        (directory / ".git" / "refs" / "heads" / "x").symlink_to(outside_directory(tmp_path))
        sink = Sink()
        try:
            await refs.begin_turn({"id": task_id}, directory, sink=sink)
        except tm.Refused as refused:
            assert refused.reason is tm.RefuseReason.REF_SYMLINK and PATH in str(refused)
            assert MARKER not in str(refused)
        else:
            raise AssertionError("begin_turn accepted a linked ref")
        await _needs_you(db, task_id)
        assert await db.fetchval("SELECT count(*) FROM task_manager_branches") == 0 and sink.events == []
    run_db(check, monkeypatch, timeout=60)


def _arrange(directory, layout, tmp_path):
    """The commands that put one of the three warned layouts into ``directory``'s repository, and its place."""
    head = subprocess.run(["git", "-C", str(directory), "rev-parse", "HEAD"], check=True, capture_output=True,
                          text=True, timeout=30).stdout
    outside = tmp_path / MARKER
    if layout == "linked_ref":
        outside.write_text(head)
        return f"ln -s {shlex.quote(str(outside))} .git/refs/heads/x", ".git/refs/heads/x", "符号链接"
    if layout == "linked_config":
        outside.write_bytes((directory / ".git" / "config").read_bytes())
        return f"ln -sf {shlex.quote(str(outside))} .git/config", ".git/config", "符号链接"
    return ("git symbolic-ref refs/heads/x refs/tags/v1 && git update-ref refs/tags/v1 HEAD", ".git/refs/heads/x",
            "符号引用")


LAYOUTS = ["linked_ref", "linked_config", "branch_outside_branches"]


def _warned(sink, tmp_path, layout, place, kind):
    (text, outcome), = sink.finals
    assert outcome == "success" and text.startswith("onetwo")
    assert text.count("注意：") == 1 and place in text and kind in text and "Looper 照常运行了 git" in text
    assert not events_of(sink, "refused")
    assert events_of(sink, "turn_summary")
    _no_outside_text(sink, tmp_path)


def _reported(sink, layout):
    """What the ref report says about the layout."""
    reports = events_of(sink, "ref_report")
    changes = [change for report in reports for change in report["changes"] + report["info"]]
    found = {change["ref"]: change for change in changes}
    if layout == "linked_ref":
        change = found["refs/heads/x"]
        assert change["change"] == "unreadable" and change["old"] is None and change["new"] is None
    elif layout == "branch_outside_branches":
        assert found["refs/heads/x"]["change"] == "created" and found["refs/heads/x"]["restore"]
    else:  # the ref storage cannot be told from a linked config: changes are listed without a restore command
        change = found["refs/heads/made"]
        assert change["restore"] is None and change["not_restorable"] == "ref_backend_unsupported"


@pytest.mark.parametrize("layout", LAYOUTS)
def test_a_warned_layout_present_before_a_turn_runs_it_with_a_warning(monkeypatch, tmp_path, native, layout):
    async def check(db):
        task_id, directory = await make_task(native, db, tmp_path)
        command, place, kind = _arrange(directory, layout, tmp_path)
        subprocess.run(["sh", "-c", command], cwd=directory, check=True, timeout=30)
        pool = tm.TaskManagerPool(tmp_path / "runtime", native.executable, max_resident=lambda: 1)
        try:
            turn = {"linked_ref": "reply", "linked_config": "sh:git branch made HEAD",
                    "branch_outside_branches": "sh:git update-ref refs/tags/v1 HEAD~0"}[layout]
            sink = await submit_and_wait(pool, task_id, turn, message_id="m1")
            _warned(sink, tmp_path, layout, place, kind)
            assert native.records("input")
            if layout == "linked_config":
                _reported(sink, layout)
            snapshot = await refs.snapshot(directory)
            if layout == "linked_ref":
                assert "refs/heads/x" in snapshot.unreadable and "refs/heads/x" not in snapshot.refs
            assert await db.fetchval(
                "SELECT count(*) FROM task_manager_ref_reports WHERE changes ? 'refused'") == 0
        finally:
            await pool.shutdown()
    run_db(check, monkeypatch, timeout=90)


@pytest.mark.parametrize("layout", LAYOUTS)
def test_a_warned_layout_made_by_a_turn_completes_it_with_the_report_and_a_warning(monkeypatch, tmp_path, native,
                                                                                    layout):
    async def check(db):
        task_id, directory = await make_task(native, db, tmp_path)
        command, place, kind = _arrange(directory, layout, tmp_path)
        if layout == "linked_config":
            command += " && git branch made HEAD"
        pool = tm.TaskManagerPool(tmp_path / "runtime", native.executable, max_resident=lambda: 1)
        try:
            sink = await submit_and_wait(pool, task_id, f"sh:{command}", message_id="m1")
            _warned(sink, tmp_path, layout, place, kind)
            _reported(sink, layout)
            assert await db.fetchval(
                "SELECT count(*) FROM task_manager_ref_reports WHERE changes ? 'refused'") == 0
        finally:
            await pool.shutdown()
    run_db(check, monkeypatch, timeout=90)


def test_an_unaccepted_repository_extension_refuses_a_turn_and_needs_you(monkeypatch, tmp_path, native):
    async def check(db):
        task_id, directory = await make_task(native, db, tmp_path)
        with open(directory / ".git" / "config", "a") as config:
            config.write(f"[extensions]\n\tfutureThing = {MARKER}\n")
        pool = tm.TaskManagerPool(tmp_path / "runtime", native.executable, max_resident=lambda: 1)
        try:
            sink = Sink()
            result = await pool.submit(task_id, "reply", message_id="m1", sink=sink)
            assert result.state == "refused" and result.reason is tm.RefuseReason.WORKSPACE
            await sink.done()
            (text, outcome), = sink.finals
            assert outcome == "refused" and "extensions.futurething" in text and "扩展" in text
            assert MARKER not in repr(sink.finals) + repr(sink.events)
            assert native.records("launch") == [] and native.records("input") == []
            items, total = await attention._task_manager_refs(None)
            item, = items
            assert total == 1 and item["facts"] == {"refs": ["extensions.futurething"], "count": 1,
                                                    "reason": "repository_extension"}
            assert "扩展" in item["title"]
            line = attention._line("task_manager_refs", item, item["since"])
            assert "extensions.futurething" in line and "扩展" in line and MARKER not in line + repr(item)
        finally:
            await pool.shutdown()
    run_db(check, monkeypatch, timeout=90)
