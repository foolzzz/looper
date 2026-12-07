"""Work-list contracts through PostgreSQL and authenticated v1 HTTP."""

import asyncio
import base64
import json
from datetime import datetime, timedelta, timezone

import pytest

from looper.agents import api_v1
from tests.db_support import DSN, run_db, v1_api

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable PostgreSQL")
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


async def seed(pool, task_id, status="running", *, project="p", activity=0, schedule=None, at=NOW,
               category="message"):
    await pool.execute("INSERT INTO projects(id,name) VALUES ($1,$1) ON CONFLICT DO NOTHING", project)
    await pool.execute("INSERT INTO tasks(id,requirement,project_id,status,schedule_id,created_at,updated_at) "
                       "VALUES ($1,$2,$3,$4,$5,$6,$6)", task_id, "x" * 240, project, status, schedule, at)
    seq = 0
    for _ in range(activity):
        seq = await pool.fetchval("INSERT INTO activity(task_id,kind,created_at,category) VALUES ($1,'phase',$2,$3) "
                                  "RETURNING seq", task_id, at + timedelta(minutes=1), category)
    return seq


def test_open_section_order_and_fields(tmp_path, monkeypatch):
    async def run(pool):
        await seed(pool, "waiting", "waiting_user", activity=1)
        await seed(pool, "gate", activity=1, at=NOW + timedelta(hours=1))
        await seed(pool, "other", project="q")
        await pool.execute("UPDATE tasks SET title='Named',goal_id='Goal' WHERE id='gate'")
        await pool.execute("UPDATE tasks SET goal_id='Fallback' WHERE id='waiting'")
        await pool.execute("INSERT INTO task_steps(id,task_id,step_index,instruction) VALUES ('g','gate',0,'gate')")
        await pool.execute("INSERT INTO task_user_gates(step_id,task_id,topic,state) VALUES ('g','gate','Decision','open')")
        async with v1_api(tmp_path, pool) as call:
            code, body = await call("tasks.work_list", {"section": "open", "project_id": "p"})
            assert code == 200, body
            result = body["result"]
            api_v1.validate_arguments(api_v1.find("POST", "/api/v1/tasks/work_list").result, result)
            assert result["counts"] == {"running": 1, "waiting_user": 1}
            assert result["next_cursor"] is None
            rows = result["items"]
            assert [r["task_id"] for r in rows] == ["gate", "waiting"]
            assert [r["title"] for r in rows] == ["Named", "Fallback"]
            assert [r["group"] for r in rows] == ["in_progress", "needs_you"]
            assert [r["waiting_gates"] for r in rows] == [1, 0]
            assert all(r["needs_you"] and r["unseen"] for r in rows)
            assert set(rows[0]) == {"task_id", "title", "requirement_head", "project_id", "project_name",
                "status", "group", "last_activity_at", "last_seq", "waiting_gates", "needs_you", "unseen", "gate_question",
                "run_no", "created_at", "ended_at"}
            assert rows[0]["requirement_head"] == "x" * 200
            assert rows[0]["last_activity_at"] == (NOW + timedelta(hours=1, minutes=1)).isoformat()
            assert rows[0]["ended_at"] is None and rows[0]["run_no"] == 1
            code, body = await call("tasks.work_list", {"section": "open", "project_id": "p", "limit": 1})
            assert code == 200 and body["result"]["next_cursor"]
            code, body = await call("tasks.work_list", {"section": "open", "project_id": "p", "limit": 1,
                                                     "cursor": body["result"]["next_cursor"]})
            assert code == 200 and [r["task_id"] for r in body["result"]["items"]] == ["waiting"]
            assert body["result"]["next_cursor"] is None
            code, body = await call("tasks.work_list", {"section": "open", "statuses": ["waiting_user"]})
            assert code == 200 and body["result"]["counts"] == {"waiting_user": 1}
            code, body = await call("tasks.work_list", {"section": "open", "project_id": "missing"})
            assert code == 200 and body["result"] == {"items": [], "counts": {}, "needs_you_total": 0,
                                                              "next_cursor": None}
    run_db(run, monkeypatch)


def test_full_list_no_cap(tmp_path, monkeypatch):
    async def run(pool):
        for i in range(120):
            # Ties exercise the id half of the keyset as well as its timestamp.
            await seed(pool, f"t{i:03}", "completed", at=NOW + timedelta(minutes=i // 2))
        await pool.execute("UPDATE tasks SET completed_at=updated_at,updated_at=updated_at+interval '1 day'")
        async with v1_api(tmp_path, pool) as call:
            ids, cursor = [], None
            for size in (50, 50, 20):
                args = {"section": "ended", "limit": 50, **({"cursor": cursor} if cursor else {})}
                code, body = await call("tasks.work_list", args)
                assert code == 200, body
                page = body["result"]
                assert len(page["items"]) == size and page["counts"] == {"completed": 120}
                ids.extend(r["task_id"] for r in page["items"])
                assert all(r["ended_at"] < r["last_activity_at"] for r in page["items"])
                cursor = page["next_cursor"]
                assert bool(cursor) == (size == 50)
            assert ids == [f"t{i:03}" for i in reversed(range(120))]
            assert len(set(ids)) == 120
    run_db(run, monkeypatch)


def test_schedule_folding(tmp_path, monkeypatch):
    async def run(pool):
        await seed(pool, "manual")
        for sid, failure in (("s1", 0), ("s2", 3)):
            await pool.execute("INSERT INTO schedules(id,name,project_id,cron,timezone,requirement,consecutive_failures) "
                               "VALUES ($1,$1,'p','* * * * *','UTC','scheduled',$2)", sid, failure)
            await seed(pool, sid + "old", schedule=sid, at=NOW)
            await seed(pool, sid + "new", "failed" if failure else "completed", schedule=sid,
                       at=NOW + timedelta(hours=1))
        async with v1_api(tmp_path, pool) as call:
            code, body = await call("tasks.work_list", {"section": "schedules", "limit": 1})
            assert code == 200 and body["result"]["next_cursor"]
            row = body["result"]["schedules"][0]
            assert row["last_task_id"] == row["schedule_id"] + "new"
            assert row["running"]
            cursor = body["result"]["next_cursor"]
            code, second = await call("tasks.work_list", {"section": "schedules", "limit": 1, "cursor": cursor})
            assert code == 200 and second["result"]["next_cursor"] is None
            assert {rows[0]["schedule_id"] for rows in (body["result"]["schedules"], second["result"]["schedules"])} == {"s1", "s2"}
            schedules = {r["schedule_id"]: r for r in body["result"]["schedules"] + second["result"]["schedules"]}
            assert schedules["s2"]["last_status"] == "failed" and schedules["s2"]["consecutive_failures"] == 3
            assert schedules["s1"]["last_status"] == "completed" and schedules["s1"]["consecutive_failures"] == 0
            await pool.execute("INSERT INTO schedules(id,name,project_id,cron,timezone,requirement) "
                               "VALUES ('empty','empty','p','* * * * *','UTC','no runs')")
            code, body = await call("tasks.work_list", {"section": "schedules", "project_id": "p"})
            empty = next(r for r in body["result"]["schedules"] if r["schedule_id"] == "empty")
            assert code == 200 and empty["last_task_id"] is None and not empty["running"]
            for section, expected in (("open", ["manual"]), ("ended", [])):
                code, body = await call("tasks.work_list", {"section": section})
                assert code == 200 and [r["task_id"] for r in body["result"]["items"]] == expected
    run_db(run, monkeypatch)


def test_unseen_per_operator(tmp_path, monkeypatch):
    async def run(pool):
        seq = await seed(pool, "active", activity=1)
        await seed(pool, "ended", "completed", activity=1)
        await seed(pool, "quiet")
        await pool.execute("INSERT INTO task_seen(principal,task_id,seen_activity_seq) VALUES ('someone-else','active',$1)", seq)
        async with v1_api(tmp_path, pool) as call:
            async def unseen():
                code, body = await call("tasks.work_list", {"section": "open"})
                assert code == 200, body
                return {r["task_id"]: r["unseen"] for r in body["result"]["items"]}
            assert await unseen() == {"active": True, "quiet": False}
            code, body = await call("tasks.mark_seen", {"task_id": "active", "seq": seq})
            assert code == 200, body
            assert not (await unseen())["active"]
            await call("tasks.mark_seen", {"task_id": "active", "seq": 0})
            assert await pool.fetchval("SELECT seen_activity_seq FROM task_seen WHERE principal='operator' AND task_id='active'") == seq
            assert not (await unseen())["active"]
            await pool.execute("INSERT INTO activity(task_id,kind,category) VALUES ('active','phase','message')")
            assert (await unseen())["active"]
            code, body = await call("tasks.work_list", {"section": "ended"})
            assert code == 200 and not body["result"]["items"][0]["unseen"]
            code, body = await call("tasks.mark_seen", {"task_id": "missing", "seq": 0})
            assert code == 404 and body["error"]["code"] == "not_found"
    run_db(run, monkeypatch)


@pytest.mark.parametrize("cursor", ["garbage", base64.b64encode(b'[]').decode(),
    base64.b64encode(json.dumps(["open", "bad-time", "id"]).encode()).decode(),
    base64.b64encode(json.dumps(["open", "2026-01-01T00:00:00", "id"]).encode()).decode(),
    base64.b64encode(json.dumps(["open", NOW.isoformat(), "\x00"]).encode()).decode(),
    base64.b64encode(json.dumps(["open", NOW.isoformat(), "\ud800"]).encode()).decode(),
    base64.b64encode(json.dumps(["ended", NOW.isoformat(), "id"]).encode()).decode()])
def test_bad_cursor(tmp_path, monkeypatch, cursor):
    async def run(pool):
        await seed(pool, "positive")
        async with v1_api(tmp_path, pool) as call:
            assert (await call("tasks.work_list", {"section": "open"}))[0] == 200
            code, body = await call("tasks.work_list", {"section": "open", "cursor": cursor})
            assert code == 400 and body["error"]["code"] == "invalid"
            assert body["error"]["field"] == "cursor"
    run_db(run, monkeypatch)


@pytest.mark.parametrize("action,args", [
    ("tasks.work_list", {"section": "open", "unknown": True}),
    ("tasks.work_list", {"section": "schedules", "statuses": ["failed"]}),
    ("tasks.work_list", {"section": "open", "statuses": []}),
    ("tasks.work_list", {"section": "open", "limit": 101}),
    ("tasks.mark_seen", {"task_id": "task", "seq": -1}),
    ("tasks.mark_seen", {"task_id": "task", "seq": 2**63}),
])
def test_invalid_request(tmp_path, monkeypatch, action, args):
    async def run(pool):
        async with v1_api(tmp_path, pool) as call:
            code, body = await call(action, args)
            assert code == 400 and body["error"]["code"] == "invalid", body
    run_db(run, monkeypatch)


def test_operator_only(tmp_path, monkeypatch):
    async def run(pool):
        await seed(pool, "task")
        async with v1_api(tmp_path, pool) as call:
            for action, args in (("tasks.work_list", {"section": "open"}),
                                 ("tasks.mark_seen", {"task_id": "task", "seq": 0})):
                code, body = await call(action, args, client=True)
                assert code == 403 and body["error"]["code"] == "forbidden", body
                assert "operator" in body["error"]["message"]
                assert (await call(action, args))[0] == 200
    run_db(run, monkeypatch)


def test_query_count(monkeypatch):
    async def run(pool):
        from looper.db import work_list
        for i in range(20):
            await seed(pool, f"task{i}", activity=1)
        for limit in (1, 20):
            queries = []
            async with pool.acquire() as conn:
                def capture(query):
                    queries.append(query.query)
                conn.add_query_logger(capture)
                monkeypatch.setattr(work_list, "get_pool", lambda: conn)
                result = await work_list.open_section(api_v1.OPERATOR, project_id=None, statuses=None, cursor=None, limit=limit)
                await asyncio.sleep(0)
                assert len(result["items"]) == limit
                assert len(queries) <= 3, queries
                conn.remove_query_logger(capture)
    run_db(run, monkeypatch)


def test_migration(monkeypatch):
    async def run(pool):
        from looper.db import connection
        from looper.db.migrations import task_work_list
        await seed(pool, "existing")
        await pool.execute("DROP TABLE task_seen; DROP INDEX idx_tasks_open; DROP INDEX idx_tasks_ended; "
                           "DELETE FROM schema_migrations WHERE name IN ('task_work_list','task_work_list_online')")
        assert (task_work_list.order, task_work_list.pending_order, task_work_list.online_order) == (2060, 2060, 2060)
        async with pool.acquire() as conn:
            assert await task_work_list.pending(conn)
            async with conn.transaction():
                await task_work_list.apply(conn, sql="", state={})
            assert await conn.fetchval("SELECT to_regclass('task_seen') IS NOT NULL")
            queries = []
            conn.add_query_logger(lambda q: queries.append(q.query))
            await connection._finish_online(conn)
            await asyncio.sleep(0)
            assert sum(q.startswith("CREATE INDEX CONCURRENTLY") for q in queries) == 2
            assert await conn.fetchval("SELECT bool_and(indisvalid) FROM pg_index WHERE indexrelid "
                                      "IN ('idx_tasks_open'::regclass,'idx_tasks_ended'::regclass)")
            queries.clear()
            assert not await task_work_list.pending(conn)
            await task_work_list.apply(conn, sql="", state={})
            await connection._finish_online(conn)
            await asyncio.sleep(0)
            assert not any(q.startswith(("CREATE", "INSERT", "ALTER", "DROP")) for q in queries)
            assert await conn.fetchval("SELECT count(*) FROM tasks WHERE id='existing'") == 1
    run_db(run, monkeypatch)


def test_unseen_counts_only_notifying_categories(tmp_path, monkeypatch):
    async def run(pool):
        # The category is the only input: the kind string is the same on every row.
        for name in ("message", "gate_opened", "step_finished", "step_failed", "progress", "none"):
            await seed(pool, name, activity=1, category=None if name == "none" else name)
        # A notifying row followed by progress stays unseen; progress after the watermark does not make it so.
        await seed(pool, "after", activity=1)
        await seed(pool, "later", activity=1, category="progress")
        async with v1_api(tmp_path, pool) as call:
            code, body = await call("tasks.work_list", {"section": "open"})
            assert code == 200, body
            unseen = {r["task_id"]: r["unseen"] for r in body["result"]["items"]}
            assert unseen == {"message": True, "gate_opened": True, "step_finished": True, "step_failed": True,
                              "progress": False, "none": False, "after": True, "later": False}
            rows = {r["task_id"]: r for r in body["result"]["items"]}
            assert rows["progress"]["last_seq"] > 0 and rows["none"]["last_seq"] > 0  # last_seq keeps every row
            after = await pool.fetchval("SELECT max(seq) FROM activity WHERE task_id='after'")
            await call("tasks.mark_seen", {"task_id": "after", "seq": after})
            await pool.execute("INSERT INTO activity(task_id,kind,category) VALUES ('after','phase','progress')")
            await pool.execute("INSERT INTO activity(task_id,kind) VALUES ('after','phase')")
            code, body = await call("tasks.work_list", {"section": "open"})
            assert {r["task_id"]: r["unseen"] for r in body["result"]["items"]}["after"] is False
            await pool.execute("INSERT INTO activity(task_id,kind,category) VALUES ('after','phase','step_failed')")
            code, body = await call("tasks.work_list", {"section": "open"})
            assert {r["task_id"]: r["unseen"] for r in body["result"]["items"]}["after"] is True
    run_db(run, monkeypatch)


async def _gate(pool, task_id, step, topic, agenda, state="open", at=NOW):
    await pool.execute("INSERT INTO task_steps(id,task_id,step_index,instruction) VALUES ($1,$2,0,'g')", step, task_id)
    await pool.execute("INSERT INTO task_user_gates(step_id,task_id,topic,agenda,state,opened_at) "
                       "VALUES ($1,$2,$3,$4::jsonb,$5,$6)", step, task_id, topic, json.dumps(agenda), state, at)


def test_gate_question_first_line(tmp_path, monkeypatch):
    async def run(pool):
        for task_id in ("multi", "long", "none", "topic", "answered", "closed", "second"):
            await seed(pool, task_id)
        await _gate(pool, "multi", "g1", "Topic", [{"id": "q1", "question": "Done?", "status": "resolved"},
                                                   {"id": "q2", "question": "\n  Which one?\nsecond line", "status": "open"}])
        await _gate(pool, "long", "g2", "Topic", [{"id": "q1", "question": "é" * 500, "status": "open"}])
        await _gate(pool, "topic", "g3", "Pick a base\nmore", [])
        await _gate(pool, "answered", "g4", "Fallback topic", [{"id": "q1", "question": "Done?", "status": "resolved"}])
        await _gate(pool, "closed", "g5", "Old", [{"id": "q1", "question": "Old?", "status": "open"}], state="cancelled")
        await _gate(pool, "second", "g6", "T", [{"id": "q1", "question": "Newer?", "status": "open"}],
                    at=NOW + timedelta(hours=1))
        await pool.execute("INSERT INTO task_steps(id,task_id,step_index,instruction) VALUES ('g7','second',1,'g')")
        await pool.execute("INSERT INTO task_user_gates(step_id,task_id,topic,agenda,state,opened_at) VALUES "
                           "('g7','second','T','[{\"id\":\"q1\",\"question\":\"Older?\",\"status\":\"open\"}]','open',$1)", NOW)
        async with v1_api(tmp_path, pool) as call:
            code, body = await call("tasks.work_list", {"section": "open"})
            assert code == 200, body
            rows = {r["task_id"]: r for r in body["result"]["items"]}
            api_v1.validate_arguments(api_v1.find("POST", "/api/v1/tasks/work_list").result, body["result"])
            assert rows["multi"]["gate_question"] == "Which one?"
            assert rows["long"]["gate_question"] == "é" * 199 + "…" and len(rows["long"]["gate_question"]) == 200
            assert rows["none"]["gate_question"] is None
            assert rows["topic"]["gate_question"] == "Pick a base"
            assert rows["answered"]["gate_question"] == "Fallback topic"
            assert rows["closed"]["gate_question"] is None and rows["closed"]["waiting_gates"] == 0
            assert rows["second"]["gate_question"] == "Older?" and rows["second"]["waiting_gates"] == 2
    run_db(run, monkeypatch)


def test_needs_you_total_spans_pages(tmp_path, monkeypatch):
    async def run(pool):
        await seed(pool, "waiting", "waiting_user", at=NOW)
        await seed(pool, "budget", "awaiting_budget", at=NOW + timedelta(minutes=1))
        await seed(pool, "gated", "executing", at=NOW + timedelta(minutes=2))
        await seed(pool, "plain", "running", at=NOW + timedelta(minutes=3))
        await seed(pool, "other", "waiting_user", project="q", at=NOW + timedelta(minutes=4))
        await _gate(pool, "gated", "g1", "T", [])
        await seed(pool, "done", "completed", at=NOW)
        await _gate(pool, "done", "g2", "T", [])
        async with v1_api(tmp_path, pool) as call:
            totals, cursor = [], None
            for _ in range(5):
                args = {"section": "open", "limit": 2, **({"cursor": cursor} if cursor else {})}
                code, body = await call("tasks.work_list", args)
                assert code == 200, body
                totals.append(body["result"]["needs_you_total"])
                cursor = body["result"]["next_cursor"]
                if cursor is None:
                    break
            assert totals == [4, 4, 4]
            code, body = await call("tasks.work_list", {"section": "open", "project_id": "p"})
            assert body["result"]["needs_you_total"] == 3
            code, body = await call("tasks.work_list", {"section": "open", "statuses": ["waiting_user"]})
            assert body["result"]["needs_you_total"] == 2
            code, body = await call("tasks.work_list", {"section": "ended"})
            assert code == 200 and body["result"]["needs_you_total"] == 0
    run_db(run, monkeypatch)


def test_schedules_failing_total_spans_pages(tmp_path, monkeypatch):
    async def run(pool):
        await seed(pool, "manual")
        await pool.execute("INSERT INTO projects(id,name) VALUES ('q','q')")
        for sid, project, failure in (("s1", "p", 0), ("s2", "p", 3), ("s3", "p", 1), ("s4", "q", 2)):
            await pool.execute(
                "INSERT INTO schedules(id,name,project_id,cron,timezone,requirement,enabled,consecutive_failures) "
                "VALUES ($1,$1,$2,'* * * * *','UTC','scheduled',true,$3)", sid, project, failure)
        async with v1_api(tmp_path, pool) as call:
            cursor, totals, seen = None, [], []
            while True:
                args = {"section": "schedules", "limit": 1, **({"cursor": cursor} if cursor else {})}
                code, body = await call("tasks.work_list", args)
                assert code == 200, body
                api_v1.validate_arguments(api_v1.find("POST", "/api/v1/tasks/work_list").result, body["result"])
                totals.append(body["result"]["failing_total"])
                seen += [r["schedule_id"] for r in body["result"]["schedules"]]
                cursor = body["result"]["next_cursor"]
                if cursor is None:
                    break
            assert totals == [3, 3, 3, 3] and sorted(seen) == ["s1", "s2", "s3", "s4"]
            code, body = await call("tasks.work_list", {"section": "schedules", "project_id": "p"})
            assert body["result"]["failing_total"] == 2
    run_db(run, monkeypatch)


def test_schedules_failing_total_is_the_schedules_page_count(tmp_path, monkeypatch):
    """The total counts exactly what the Schedules page lists, for every way a schedule counts as failing."""
    async def run(pool):
        from looper.db import schedules
        await pool.execute("INSERT INTO projects(id,name) VALUES ('p','p'),('q','q')")
        kinds = {  # schedule id -> (project, extra columns)
            "healthy": ("p", ""), "failures": ("p", ", enabled=true, consecutive_failures=2"),
            "failures_alert": ("p", ", enabled=true, failures_alert_at=now()"),
            "stale": ("p", ", enabled=true, stale_alert_at=now()"),
            "deadline": ("q", ", enabled=true, deadline_alert_at=now()"),
            "overlap": ("q", ", enabled=true, overlap_alert_at=now()"),
            "unanswered": ("q", ", enabled=false, pause_reason='unanswered', paused_at=now()"),
            "paused_other": ("q", ", enabled=false, pause_reason='operator', paused_at=now()"),
        }
        for sid, (project, extra) in kinds.items():
            await pool.execute("INSERT INTO schedules(id,name,project_id,cron,timezone,requirement) "
                               "VALUES ($1,$1,$2,'* * * * *','UTC','scheduled')", sid, project)
            if extra:
                await pool.execute(f"UPDATE schedules SET {extra[2:]} WHERE id=$1", sid)
        listed = {r["id"] for r in await schedules.failing(db=pool)}
        assert listed == set(kinds) - {"healthy", "paused_other"}
        async with v1_api(tmp_path, pool) as call:
            for project, expected in ((None, len(listed)), ("p", 3), ("q", 3)):
                cursor, totals = None, []
                while True:
                    args = {"section": "schedules", "limit": 2, **({"project_id": project} if project else {}),
                            **({"cursor": cursor} if cursor else {})}
                    code, body = await call("tasks.work_list", args)
                    assert code == 200, body
                    totals.append(body["result"]["failing_total"])
                    cursor = body["result"]["next_cursor"]
                    if cursor is None:
                        break
                assert set(totals) == {expected}, (project, totals)
            # Each kind alone moves the total: none of them is missing from it.
            for sid in listed:
                await pool.execute("UPDATE schedules SET consecutive_failures=0,failures_alert_at=NULL,"
                                   "stale_alert_at=NULL,deadline_alert_at=NULL,overlap_alert_at=NULL,"
                                   "enabled=true,pause_reason=NULL,paused_at=NULL")
                await pool.execute(f"UPDATE schedules SET {kinds[sid][1][2:] or 'enabled=true'} WHERE id=$1", sid)
                code, body = await call("tasks.work_list", {"section": "schedules"})
                assert body["result"]["failing_total"] == 1 == len(await schedules.failing(db=pool)), sid
    run_db(run, monkeypatch)


def test_worker_output_does_not_make_a_task_unread_but_a_planner_message_does(tmp_path, monkeypatch):
    async def run(pool):
        from looper.db import activity
        category = activity.ActivityCategory
        await seed(pool, "streaming")
        await seed(pool, "answered")
        for i in range(5):  # a running task whose Worker keeps writing text
            await activity.insert_activity(task_id="streaming", worker="w", kind="text", summary=f"output {i}",
                                           category=category.PROGRESS, pool=pool)
        await activity.insert_activity(task_id="answered", worker="w", kind="text", summary="output",
                                       category=category.PROGRESS, pool=pool)
        await activity.insert_activity(task_id="answered", worker="planner", kind="phase",
                                       summary="Planner answered a change", category=category.MESSAGE, pool=pool)
        async with v1_api(tmp_path, pool) as call:
            code, body = await call("tasks.work_list", {"section": "open"})
            assert code == 200, body
            assert {r["task_id"]: r["unseen"] for r in body["result"]["items"]} == {"streaming": False,
                                                                                    "answered": True}
    run_db(run, monkeypatch)


def test_the_unread_probe_is_served_by_the_partial_index(monkeypatch):
    """The probe's predicate is the index's predicate, so its cost does not grow with a task's progress rows."""
    async def run(pool):
        from looper.db import activity, work_list
        from looper.db.migrations import activity_category
        index = activity_category.INDEXES[0][1]
        assert index.endswith("WHERE " + activity.NOTIFYING_PREDICATE)
        await seed(pool, "t")
        await pool.execute("INSERT INTO activity(task_id,kind,category) SELECT 't','phase','progress' "
                           "FROM generate_series(1,3000)")
        await pool.execute("INSERT INTO activity(task_id,kind,category) VALUES ('t','phase','message')")
        await pool.execute("ANALYZE activity")
        plan = "\n".join(r[0] for r in await pool.fetch(
            "EXPLAIN SELECT seq FROM activity WHERE task_id='t' AND " + activity.NOTIFYING_PREDICATE
            + " ORDER BY seq DESC LIMIT 1"))
        assert "idx_activity_task_notifying" in plan, plan
        assert activity.NOTIFYING_PREDICATE in work_list._OPEN_SQL and activity.NOTIFYING_PREDICATE in work_list._ENDED_SQL
    run_db(run, monkeypatch)
