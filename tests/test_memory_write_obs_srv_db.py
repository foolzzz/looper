"""Memory writing through obs-srv: the settings, the write, the conflict and the unknown-outcome recovery, against a
stateful fake of obs-srv's API. The ``files`` path is covered by ``test_memory_write_db.py``."""

import asyncio
from datetime import datetime, timezone

import pytest

from looper.agents import (memory_actions, memory_diff, memory_draft, memory_model as model, memory_settings,
                           memory_write as writer, vault, vault_obs_srv)
from looper.agents.ops import ErrorCode, OpError
from looper.db import memory as store
from tests import memory_support as sup
from tests.db_support import DSN, run_db
from tests.obs_srv_fake import TOKEN, FakeObs, sha

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

INDEX_TEXT = "## Index\n"
NOTES = {"mem/prefs/_index.md": INDEX_TEXT, "mem/AGENTS.md": "Synthetic rules\n", "mine/notes.md": "personal\n"}


@pytest.fixture
def obs():
    fake = FakeObs(NOTES)
    yield fake
    fake.close()


async def configure(fake, pool, **extra):
    await vault.update_settings({"backend": "obs-srv", "obs_srv_scope": "whole_vault", "obs_srv_url": fake.url, "obs_srv_token": TOKEN,
                                 "writable": [], **extra})
    await memory_settings.update_settings({
        "enabled": True, "root": "mem", "rules_files": ["mem/AGENTS.md"], "required_frontmatter": ["kind"],
        "targets": {"preference": {"shape": "note", "folders": ["prefs"], "index": "prefs/_index.md"}}}, db=pool)
    settings, problem = await memory_settings.load(pool)
    assert problem is None
    return settings


async def confirmed(pool, settings, *, changes=None, statement="Conclusion first"):
    cid = await sup.candidate(pool, statement=statement)
    row = {"id": cid, "kind": "preference", "title": statement}
    async with store.transaction(pool) as conn:
        revised = await store.add_revision(
            conn, cid, action="draft", actor="system", via="system", made_by="draft",
            changes=changes or [sup.NOTE, sup.INDEX], title=statement, subject=writer.subject(settings, row),
            diff_stats={}, note_path=next((c["path"] for c in changes or [sup.NOTE] if c["op"] == "create_note"), None), pending_days=7, now=datetime.now(timezone.utc))
    await sup.move(pool, cid, "confirmed", "confirm", actor="user", via="dashboard",
                   content_hash=revised["content_hash"])
    return cid


async def state(pool, cid):
    return (await store.get(cid, db=pool))["candidate"]


def test_settings_save_without_git_fields_and_report_the_backend(monkeypatch, obs):
    async def check(pool):
        settings = await configure(obs, pool)
        assert settings.branch is None and settings.worktree_root is None and settings.commit_prefix == "mem"
        view = await memory_settings.settings_view(pool)
        assert view["enabled"] and view["backend"] == "obs-srv" and view["problem"] is None
        report = await memory_settings.check(runtime_root=None, db=pool)
        assert report["ok"] and [c["name"] for c in report["checks"]] == ["setting", "obs_srv", "push_channel"]
        with pytest.raises(memory_settings.SettingsError, match="branch and worktree_root"):
            await memory_settings.update_settings({"enabled": True, "root": "mem", "branch": "main"}, db=pool)
        obs.notes.pop("mem/prefs/_index.md")
        with pytest.raises(memory_settings.SettingsError, match="_index.md does not exist in obs-srv"):
            await configure(obs, pool)
        assert not (await memory_settings.check(runtime_root=None, db=pool))["ok"]
        obs.notes["mem/prefs/_index.md"] = INDEX_TEXT
        impact = await memory_settings.confirmation_impact(
            {"enabled": True, "root": "mem", "targets": {"preference": {
                "shape": "note", "folders": ["prefs"], "index": "prefs/_index.md"}}}, runtime_root=None, db=pool)
        assert impact is None  # already enabled with the same push target

    run_db(check, monkeypatch, timeout=40)


def test_write_is_one_apply_with_sha_checks_and_a_recoverable_reason(monkeypatch, obs):
    async def check(pool):
        settings = await configure(obs, pool)
        cid = await confirmed(pool, settings)
        assert await writer.MemoryWriteService(None, db=pool).run_once()
        row = await state(pool, cid)
        assert row["state"] == "written" and row["commit_sha"] == obs.commits[-1]["hash"]
        (apply,) = obs.applies()
        assert [(op["path"], op["sha256"]) for op in apply["ops"]] == [
            (sup.NOTE["path"], ""), (sup.INDEX["path"], sha(INDEX_TEXT))]
        assert apply["reason"].startswith(
            f"looper: manager memory: {model.format_id(cid)} a1 rev1 {row['content_hash'][:12]}: ")
        assert "\n" not in apply["reason"]
        assert obs.notes[sup.NOTE["path"]] == sup.NOTE["content"]
        assert obs.notes[sup.INDEX["path"]].splitlines() == ["## Index", sup.INDEX["line"]]

    run_db(check, monkeypatch, timeout=40)


def test_two_candidates_append_to_the_same_index_one_after_the_other(monkeypatch, obs):
    async def check(pool):
        settings = await configure(obs, pool)
        first = await confirmed(pool, settings, changes=[sup.INDEX])
        second = await confirmed(pool, settings, statement="Another memory",
                                 changes=[{**sup.INDEX, "line": "- [[another]] another conclusion"}])
        service = writer.MemoryWriteService(None, db=pool)
        assert await service.run_once() and await service.run_once()
        assert [(await state(pool, cid))["state"] for cid in (first, second)] == ["written"] * 2
        assert obs.notes[sup.INDEX["path"]].splitlines() == ["## Index", sup.INDEX["line"],
                                                              "- [[another]] another conclusion"]

    run_db(check, monkeypatch, timeout=50)


def test_a_note_changed_between_read_and_write_is_a_conflict_and_nothing_is_applied(monkeypatch, obs):
    async def check(pool):
        settings = await configure(obs, pool)
        cid = await confirmed(pool, settings)
        real = vault_obs_srv.apply_writes

        async def raced(config, files, reason):
            obs.notes[sup.INDEX["path"]] = "## Index\nsomeone else's line\n"
            return await real(config, files, reason)

        monkeypatch.setattr(vault_obs_srv, "apply_writes", raced)
        assert await writer.MemoryWriteService(None, db=pool).run_once()
        row = await state(pool, cid)
        assert row["state"] == "drafting"  # a conflict, queued once for a fresh draft
        events = await pool.fetch("SELECT action FROM memory_candidate_events WHERE candidate_id = $1", cid)
        assert {"conflict", "redraft"} <= {event["action"] for event in events}
        assert sup.NOTE["path"] not in obs.notes  # all or nothing
        assert [c["subject"] for c in obs.commits] == ["Seed"]

    run_db(check, monkeypatch, timeout=40)


def test_a_timeout_after_the_write_is_settled_from_history_and_not_written_twice(monkeypatch, obs):
    async def check(pool):
        settings = await configure(obs, pool)
        cid = await confirmed(pool, settings)
        monkeypatch.setattr(vault_obs_srv, "TIMEOUT_SECONDS", 0.3)
        obs.timeout_next_apply = 1.0
        assert await writer.MemoryWriteService(None, db=pool).run_once()
        row = await state(pool, cid)
        assert row["state"] == "written" and row["commit_sha"] == obs.commits[-1]["hash"]
        assert len(obs.applies()) == 1 and len(obs.commits) == 2

    run_db(check, monkeypatch, timeout=40)


def test_an_unreachable_write_that_never_happened_is_retried_once_obs_srv_answers(monkeypatch, obs):
    async def check(pool):
        settings = await configure(obs, pool)
        cid = await confirmed(pool, settings)
        real = vault_obs_srv.apply_writes
        calls = []

        async def flaky(config, files, reason):
            calls.append(reason)
            if len(calls) == 1:
                raise vault_obs_srv.Transient(ErrorCode.UNAVAILABLE, "obs-srv is unreachable for write: ConnectError")
            return await real(config, files, reason)

        monkeypatch.setattr(vault_obs_srv, "apply_writes", flaky)
        service = writer.MemoryWriteService(None, db=pool)
        assert not await service.run_once()  # not reached: deferred to the next tick
        assert (await state(pool, cid))["state"] == "confirmed" and len(obs.commits) == 1
        assert await service.run_once()
        row = await state(pool, cid)
        assert row["state"] == "written" and len(obs.commits) == 2
        assert calls[0].replace(" a1 ", " a2 ") == calls[1]  # the same write, as the next attempt

    run_db(check, monkeypatch, timeout=40)


def test_recovery_refuses_a_history_that_does_not_match_the_confirmed_changes(monkeypatch, obs):
    async def check(pool):
        settings = await configure(obs, pool)
        cid = await confirmed(pool, settings)
        await sup.move(pool, cid, "writing", "claim", note="x")
        found = await store.get(cid, db=pool)
        # A commit with this candidate's reason but other content: recovery must not report it as the write.
        obs.commits.append({"hash": "a" * 40, "subject": writer.reason_line(found),
                            "before": {sup.NOTE["path"]: None}, "files": {sup.NOTE["path"]: "tampered\n"}})
        obs.notes[sup.NOTE["path"]] = "tampered\n"
        config, _ = await vault.load_any()
        with pytest.raises(writer.WriteFailure) as caught:
            await writer._recover_obs_srv(config, settings, found)
        assert caught.value.reason.value == "commit_mismatch"

    run_db(check, monkeypatch, timeout=40)


async def one_pass(pool, cid):
    service = writer.MemoryWriteService(None, db=pool)
    assert await service.run_once()
    return service


async def last_note(pool, cid):
    return await pool.fetchval("SELECT note FROM memory_candidate_events WHERE candidate_id = $1 "
                               "AND note IS NOT NULL ORDER BY id DESC LIMIT 1", cid)


@pytest.mark.parametrize("how,state_,reason,note", [
    ("token", "blocked", "vault_problem", "obs_srv_token_rejected"),
    ("forbidden", "blocked", "vault_problem", "obs_srv_forbidden"),
    ("invalid", "blocked", "vault_problem", "obs_srv_refused"),
    ("nocommit", "blocked", "vault_problem", "vault_problem"),
    ("precondition", "drafting", "base_changed", "base_changed")])
def test_a_definite_refusal_fails_the_write_with_its_reason_and_asks_no_history(
        monkeypatch, obs, how, state_, reason, note):
    async def check(pool):
        settings = await configure(obs, pool)
        cid = await confirmed(pool, settings)
        if how == "token":
            obs.token_rejected = True
        elif how == "forbidden":
            obs.refuse_apply = (403, "forbidden", "writes to this space are denied")
        elif how == "invalid":
            obs.refuse_apply = (400, "bad_request", "path is not allowed")
        elif how == "precondition":
            obs.refuse_apply = (409, "conflict", "op 0 (write x): sha256 mismatch: the file changed since it was read")
        else:
            obs.no_commit = True
        await one_pass(pool, cid)
        row = await state(pool, cid)
        assert (row["state"], row["reason"]) == (state_, reason if state_ != "drafting" else row["reason"])
        events = await pool.fetch("SELECT action, note FROM memory_candidate_events WHERE candidate_id = $1", cid)
        assert note in {event["note"] for event in events}
        assert len(obs.applies()) == (0 if how == "token" else 1)  # not retried; the token fails at the first read
        # no history guess, except that a conflict first makes sure an earlier attempt did not land late
        assert obs.history_requests == (2 if how == "precondition" else 0)

    run_db(check, monkeypatch, timeout=40)


def test_a_rate_limited_write_is_tried_again_a_bounded_number_of_times(monkeypatch, obs):
    async def check(pool):
        settings = await configure(obs, pool)
        cid = await confirmed(pool, settings)
        obs.refuse_apply = (429, "rate_limited", "slow down")
        service = writer.MemoryWriteService(None, db=pool)
        seen = []
        for _ in range(3):
            assert not await service.run_once()  # deferred: the loop waits a tick before the next claim
            seen.append((await state(pool, cid))["state"])
        assert seen == ["confirmed", "confirmed", "blocked"] and len(obs.applies()) == 3
        assert await last_note(pool, cid) == "obs_srv_unavailable"
        obs.refuse_apply = None
        assert obs.history_requests == 0 and len(obs.commits) == 1  # nothing was ever written

    run_db(check, monkeypatch, timeout=60)


def test_an_unreachable_obs_srv_is_retried_a_bounded_number_of_times(monkeypatch, obs):
    async def check(pool):
        settings = await configure(obs, pool)
        cid = await confirmed(pool, settings)
        obs.close()  # nothing listens: the connection is refused before anything is sent
        service = writer.MemoryWriteService(None, db=pool)
        for _ in range(3):
            await service.run_once()
        row = await state(pool, cid)
        assert (row["state"], row["reason"]) == ("blocked", "vault_problem")
        assert await last_note(pool, cid) == "obs_srv_unavailable"

    run_db(check, monkeypatch, timeout=60)


def test_a_write_left_unknown_is_settled_on_a_later_pass_without_a_restart(monkeypatch, obs):
    async def check(pool):
        settings = await configure(obs, pool)
        cid = await confirmed(pool, settings)
        monkeypatch.setattr(vault_obs_srv, "TIMEOUT_SECONDS", 0.3)
        monkeypatch.setattr(writer, "SETTLE_SECONDS", 0.0)
        obs.timeout_next_apply = 1.0  # applied, answer lost
        obs.history_status = 503  # and the history cannot be asked yet
        service = writer.MemoryWriteService(None, db=pool)
        assert await service.run_once()
        assert (await state(pool, cid))["state"] == "writing"
        assert not await service.run_once()  # nothing else to claim: the writing row is asked about again
        assert (await state(pool, cid))["state"] == "writing"
        obs.history_status = None
        await service.run_once()
        row = await state(pool, cid)
        assert row["state"] == "written" and row["commit_sha"] == obs.commits[-1]["hash"]
        assert len(obs.applies()) == 1 and len(obs.commits) == 2

    run_db(check, monkeypatch, timeout=60)


def test_a_write_that_lands_after_the_timeout_is_found_by_waiting_not_written_twice(monkeypatch, obs):
    async def check(pool):
        settings = await configure(obs, pool)
        cid = await confirmed(pool, settings)
        monkeypatch.setattr(vault_obs_srv, "TIMEOUT_SECONDS", 0.3)
        monkeypatch.setattr(writer, "SETTLE_SECONDS", 4.0)
        monkeypatch.setattr(writer, "SETTLE_INTERVAL", 0.1)
        obs.hold_apply = 1.0  # obs-srv is still busy when the client gives up: nothing is in its history yet
        assert await writer.MemoryWriteService(None, db=pool).run_once()
        row = await state(pool, cid)
        assert row["state"] == "written" and row["commit_sha"] == obs.commits[-1]["hash"]
        assert len(obs.applies()) == 1 and len(obs.commits) == 2

    run_db(check, monkeypatch, timeout=60)


def test_a_write_that_never_lands_is_absent_after_the_wait_and_is_written_once_more(monkeypatch, obs):
    async def check(pool):
        settings = await configure(obs, pool)
        cid = await confirmed(pool, settings)
        real = vault_obs_srv.apply_writes
        calls = []

        async def lost(config, files, reason):
            calls.append(reason)
            if len(calls) == 1:
                raise vault_obs_srv.Undecided("obs-srv did not answer write within 15 s")
            return await real(config, files, reason)

        monkeypatch.setattr(vault_obs_srv, "apply_writes", lost)
        monkeypatch.setattr(writer, "SETTLE_SECONDS", 0.4)
        monkeypatch.setattr(writer, "SETTLE_INTERVAL", 0.1)
        service = writer.MemoryWriteService(None, db=pool)
        assert await service.run_once()
        assert (await state(pool, cid))["state"] == "confirmed"
        assert await service.run_once()
        assert (await state(pool, cid))["state"] == "written" and len(obs.commits) == 2

    run_db(check, monkeypatch, timeout=60)


def test_a_disabled_writer_makes_no_obs_srv_requests(monkeypatch, obs):
    async def check(pool):
        settings = await configure(obs, pool)
        cid = await confirmed(pool, settings)
        await pool.execute("UPDATE system_settings SET value = replace(value, 'true', 'false') WHERE key = 'memory_write'")
        before = len(obs.requests)
        service = writer.MemoryWriteService(None, db=pool)
        assert not await service.run_once()
        await service.reconcile()
        assert (await state(pool, cid))["state"] == "confirmed" and len(obs.requests) == before

    run_db(check, monkeypatch, timeout=30)


def test_previews_read_through_obs_srv(monkeypatch, obs):
    async def check(pool):
        settings = await configure(obs, pool)
        cid = await confirmed(pool, settings)
        detail = await store.get(cid, db=pool)
        diffs, problem = await memory_diff.revision_diffs("confirmed", detail["revision"]["changes"], pool)
        assert problem is None and sup.NOTE["path"] in diffs and "+Conclusion first." in diffs[sup.NOTE["path"]]
        obs.notes[sup.NOTE["path"]] = "already here\n"
        diffs, problem = await memory_diff.revision_diffs("confirmed", detail["revision"]["changes"], pool)
        assert diffs == {} and problem == "base_changed"

    run_db(check, monkeypatch, timeout=40)


def test_the_commit_reason_names_the_tasks_and_leads_a_candidate_came_from():
    found = {"sources": [{"kind": "journal", "task_id": "t-1"}, {"kind": "journal", "task_id": "t-1"},
                         {"kind": "lead", "lead_id": 7}, {"kind": "manager_turn"}],
             "candidate": {"id": 42, "attempts": 2, "revision": 3, "content_hash": "ab" * 32, "title": "A  title\nhere"}}
    assert writer.reason_line(found) == "looper: task t-1, lead-7, manager memory: M-0042 a2 rev3 abababababab: A title here"
    assert writer.reason_pattern(found["candidate"]).search(writer.reason_line(found))
    assert not writer.reason_pattern(found["candidate"]).search(
        writer.reason_line({**found, "candidate": {**found["candidate"], "revision": 30}}))


def test_recovery_is_not_misled_by_a_commit_that_lands_between_two_history_reads(monkeypatch, obs):
    async def check(pool):
        settings = await configure(obs, pool)
        cid = await confirmed(pool, settings)
        assert await writer.MemoryWriteService(None, db=pool).run_once()
        written = await store.get(cid, db=pool)
        real, calls = vault_obs_srv.history, []

        async def lagging(config, path, limit=50):
            calls.append(path)
            return [] if len(calls) == 1 else await real(config, path, limit)  # the first note's history predates it

        monkeypatch.setattr(vault_obs_srv, "history", lagging)
        config, _ = await vault.load_any()
        found = {**written, "candidate": {**written["candidate"], "state": "writing"}}
        assert await writer._recover_obs_srv(config, settings, found) == obs.commits[-1]["hash"]

    run_db(check, monkeypatch, timeout=40)


WRITE_SCOPE_BODY = 'this key may not write space "inbox"; it may write: codex-mem'


def test_a_write_scope_refusal_is_typed_not_retried_and_names_the_writable_spaces(monkeypatch, obs):
    async def check(pool):
        settings = await configure(obs, pool)
        cid = await confirmed(pool, settings)
        obs.refuse_apply = (403, "forbidden", WRITE_SCOPE_BODY)
        await one_pass(pool, cid)
        row = await state(pool, cid)
        assert (row["state"], row["reason"]) == ("blocked", "vault_problem")
        assert await last_note(pool, cid) == "obs_srv_forbidden: writable spaces codex-mem"
        assert len(obs.applies()) == 1 and obs.history_requests == 0  # no retry, never "outcome unknown"

    run_db(check, monkeypatch, timeout=40)


@pytest.mark.parametrize("message,spaces", [
    (WRITE_SCOPE_BODY, ("codex-mem",)),
    ('this key may not write space "root"; it may write: codex-mem, notes_2', ("codex-mem", "notes_2")),
    ("this key may not write space \"x\"; it may write: ../../etc, a b", ()),
    ("writes to this space are denied", ())])
def test_the_writable_spaces_are_parsed_from_the_refusal_and_never_quote_other_text(message, spaces):
    import httpx
    response = httpx.Response(403, json={"error": {"code": "forbidden", "message": message}})
    error = vault_obs_srv._refusal(response, "write")
    assert isinstance(error, vault_obs_srv.WriteScopeRefused) == bool(spaces)
    assert getattr(error, "writable_spaces", ()) == spaces
    assert error.code is ErrorCode.FORBIDDEN


def test_startup_reconciliation_waits_for_a_write_that_lands_late_and_does_not_write_it_again(monkeypatch, obs):
    async def check(pool):
        settings = await configure(obs, pool)
        cid = await confirmed(pool, settings)
        monkeypatch.setattr(vault_obs_srv, "TIMEOUT_SECONDS", 0.3)
        monkeypatch.setattr(writer, "SETTLE_SECONDS", 4.0)
        monkeypatch.setattr(writer, "SETTLE_INTERVAL", 0.1)
        await sup.move(pool, cid, "writing", "claim", note="x")
        found = await store.get(cid, db=pool)
        late = {"hash": "b" * 40, "subject": writer.reason_line(found),
                "before": {sup.NOTE["path"]: None, sup.INDEX["path"]: INDEX_TEXT},
                "files": {sup.NOTE["path"]: sup.NOTE["content"],
                          sup.INDEX["path"]: INDEX_TEXT + sup.INDEX["line"] + "\n"}}

        async def land():
            await asyncio.sleep(0.8)  # the write the dead process sent lands after the restart's first look
            obs.commits.append(late)
            obs.notes.update(late["files"])

        landing = asyncio.create_task(land())
        await writer.MemoryWriteService(None, db=pool).reconcile()
        await landing
        assert (await state(pool, cid))["state"] == "written" and not obs.applies()

    run_db(check, monkeypatch, timeout=60)


def test_the_settle_wait_holds_no_lock_on_the_settings_rows(monkeypatch, obs):
    async def check(pool):
        settings = await configure(obs, pool)
        cid = await confirmed(pool, settings)
        monkeypatch.setattr(vault_obs_srv, "TIMEOUT_SECONDS", 0.3)
        monkeypatch.setattr(writer, "SETTLE_SECONDS", 0.5)
        monkeypatch.setattr(writer, "SETTLE_INTERVAL", 0.1)
        obs.timeout_next_apply = 1.0  # applied, answer lost: the write is settled from history
        real = writer._recover_obs_srv
        probes = []

        async def watched(config, settings_, found, *, settle=0.0):
            if settle:  # the wait is on: a writer of the settings rows must not be blocked by it
                async with pool.acquire() as other, other.transaction():
                    try:
                        await other.fetch("SELECT key FROM system_settings WHERE key = ANY($1::text[]) FOR UPDATE NOWAIT",
                                          [model.SETTING_KEY, vault.SETTING_KEY])
                        probes.append("free")
                    except Exception as error:  # asyncpg LockNotAvailableError
                        probes.append(type(error).__name__)
            return await real(config, settings_, found, settle=settle)

        monkeypatch.setattr(writer, "_recover_obs_srv", watched)
        assert await writer.MemoryWriteService(None, db=pool).run_once()
        assert probes == ["free"]
        row = await state(pool, cid)
        assert row["state"] == "written" and row["commit_sha"] == obs.commits[-1]["hash"]
        assert len(obs.applies()) == 1

    run_db(check, monkeypatch, timeout=60)


def test_a_validation_error_while_settling_blocks_the_candidate_and_the_loop_keeps_serving(monkeypatch, obs):
    async def check(pool):
        settings = await configure(obs, pool)
        first = await confirmed(pool, settings)
        second = await confirmed(pool, settings, statement="Another memory",
                                 changes=[{**sup.INDEX, "line": "- [[another]] another conclusion"}])
        monkeypatch.setattr(vault_obs_srv, "TIMEOUT_SECONDS", 0.3)
        monkeypatch.setattr(writer, "SETTLE_SECONDS", 0.5)
        monkeypatch.setattr(writer, "SETTLE_INTERVAL", 0.1)
        obs.timeout_next_apply = 1.0  # answer lost: the first candidate is settled from history
        real = writer._recover_obs_srv

        async def invalid(config, settings_, found, *, settle=0.0):
            if settle:  # the settings changed under the write: validate_changes raises ValueError
                raise ValueError("settings changed")
            return await real(config, settings_, found, settle=settle)

        monkeypatch.setattr(writer, "_recover_obs_srv", invalid)
        service = writer.MemoryWriteService(None, db=pool)
        assert await service.run_once()
        row = await state(pool, first)
        assert row["state"] == "blocked" and row["reason"] == "vault_problem"
        assert await service.run_once()  # the loop is still alive and serves the next candidate
        assert (await state(pool, second))["state"] == "written"

    run_db(check, monkeypatch, timeout=60)
