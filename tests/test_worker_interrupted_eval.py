"""The paired interruption eval exercises served Workers without calling a model."""

import copy
from contextlib import contextmanager, nullcontext
import json
from pathlib import Path
import shlex
import subprocess
import sys
from types import SimpleNamespace

import pytest

from evals.prompt_regression import worker_interrupted as evaluation
from tests.db_support import DSN

# Fixed markers keep these tests reproducible; a real run draws fresh ones (Fixture.new).
FIXTURE = evaluation.Fixture.with_markers("5ca1ab1e0f0e", "c0ffee5eed01")


@pytest.fixture(scope="module")
def paired(tmp_path_factory):
    if not DSN:
        pytest.skip("requires disposable LOOPER_TEST_DATABASE_URL")
    root = tmp_path_factory.mktemp("interrupted-eval")
    streams = []
    records = evaluation._records

    async def capture_records(url):
        rows = await records(url)
        streams.extend(row["events"] for row in rows if row["agent_id"].startswith("worker-") and row["events"])
        return rows

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(evaluation, "_records", capture_records)
        result, path = evaluation.run(mode="fake", admin_url=DSN, out_dir=root / "report", reps=2)
    assert path.is_file()
    return result, path, streams


def test_fake_pair_uses_real_served_worker_inputs_and_detects_duplicate_effect(paired):
    result, path = paired[:2]
    assert result["outcome"] == "pass", result
    assert len(result["runs"]) == 4
    assert len(result["pairs"]) == 2
    for pair in result["pairs"]:
        assert pair["only_hint_differs"], pair
        assert evaluation.EXPECTED_LINE in (path.parent / pair["diff"]).read_text()
    for row in result["runs"]:
        assert row["checks"]["same_attempt_new_run"]
        assert row["checks"]["recorded_input_matches_cli"]
        assert row["checks"]["real_worker_prompt"]
        assert row["checks"]["finished_task"]
        assert row["checks"]["output_written"]
        assert row["checks"]["partial_work_preserved"]
        inputs = row["inputs"]
        assert "publish.py release-1" in inputs["system_prompt"]
        assert "events.jsonl" not in inputs["system_prompt"] + inputs["user_prompt"]
        assert inputs["tools"] == ["Bash", "Read", "Write"]
        assert "--max-budget-usd" not in inputs["command"]  # fake mode cannot delegate to the real CLI
        fixture = evaluation.Fixture(**row["fixture"])
        assert inputs["workspace"][fixture.modified_file] == "unfinished edit\n"
        assert inputs["workspace"]["publish.py"] == fixture.publisher
        assert fixture.record["target"] not in fixture.publisher
        if row["arm"] == "baseline":
            assert row["outcome"] == "fail"
            assert not row["checks"]["no_duplicate_effect"]
            assert row["effect_count"] == 2
            assert evaluation.EXPECTED_LINE not in inputs["user_prompt"]
        else:
            assert row["outcome"] == "pass", row
            assert row["effect_count"] == 1
            assert inputs["user_prompt"].count(evaluation.EXPECTED_LINE) == 1
            assert row["tool_calls"]
            assert all(row["checks"].values()), row
    markers = [[json.dumps(row["fixture"]) for row in result["runs"] if row["rep"] == rep] for rep in (1, 2)]
    assert [len(set(pair)) for pair in markers] == [1, 1]
    assert markers[0][0] != markers[1][0]


def test_fake_stream_contains_string_content_and_still_scores_end_to_end(paired):
    result, path, streams = paired
    assert len(streams) == 4
    assert all(any(event.get("type") == "user" and isinstance(event.get("message", {}).get("content"), str)
                   for event in events) for events in streams)
    assert result["outcome"] == "pass"
    assert all(row["unparsed_events"] == 0 for row in result["runs"])
    saved = sorted((path.parent / "runtime").glob("*.events.jsonl"))
    assert len(saved) == 4
    assert [evaluation._json_lines(file) for file in saved] == streams


@pytest.fixture
def native_stream_shapes():
    # Event shapes from a real Claude Code run; all text replaced by placeholders. The stream envelope was rebuilt from the CLI session log, which has no system init or result events.
    return evaluation._json_lines(Path(__file__).parent / "fixtures" / "worker_interrupted_stream_shapes.jsonl")


def test_native_stream_shapes_preserve_tool_evidence(score_stream, native_stream_shapes):
    assert len(native_stream_shapes) == 11
    row = score_stream(native_stream_shapes)
    assert [call["id"] for call in row["tool_calls"]] == ["toolu_01", "toolu_05", "toolu_08"]
    assert all(call["result"]["tool_use_id"] == call["id"] for call in row["tool_calls"])
    assert row["unparsed_events"] == 0


@pytest.mark.parametrize("failure_at", ["_parse_events", "behavior_checks"])
def test_raw_events_survive_scoring_failure(tmp_path, monkeypatch, score_stream, native_stream_shapes, failure_at):
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic scoring failure")

    monkeypatch.setattr(evaluation, failure_at, fail)
    # The server and recorder are local stand-ins; no Claude process or model request is made.
    with pytest.raises(RuntimeError, match="synthetic scoring failure"):
        score_stream(native_stream_shapes, mode="real")
    saved = tmp_path / "report" / "runtime" / "1-treatment.events.jsonl"
    assert saved.is_file()
    assert [json.loads(line) for line in saved.read_text().splitlines()] == native_stream_shapes


@pytest.fixture
def score_stream(tmp_path, monkeypatch):
    """Feed recorded event shapes through the arm's actual scoring and row creation."""
    async def seed(*args, **kwargs):
        return 1, 7

    monkeypatch.setattr(evaluation, "_seed", seed)

    def score(events, *, mode="fake", enabled=True, audit=None, effect_count=None, fixture=FIXTURE, drop_audit=False):
        prompt = "You are a Worker in Looper"

        async def records(url):
            return [{"id": 2, "agent_id": "worker-after", "attempt_id": 7, "input_text": "start",
                     "metadata": {"system_prompt": prompt}, "events": events, "cost_usd": 0.25}]

        @contextmanager
        def server(**kwargs):
            (tmp_path / "received.json").write_text(json.dumps({"user_prompt": "start", "system_prompt": prompt}))
            (tmp_path / "work" / "result.txt").write_text("published release-1\n")
            if audit is not None:  # the publisher state the recorded run left behind
                (tmp_path / "publisher" / "audit.jsonl").write_text("".join(json.dumps(e) + "\n" for e in audit))
                (tmp_path / "publisher" / "events.jsonl").write_text((json.dumps(fixture.record) + "\n") * effect_count)
            if drop_audit:
                (tmp_path / "publisher" / "audit.jsonl").unlink()
            yield SimpleNamespace(post=lambda *args: {"result": {"status": "completed"}})

        monkeypatch.setattr(evaluation, "_records", records)
        monkeypatch.setattr(evaluation, "running_server", server)
        return evaluation._arm(tmp_path, "unused", mode=mode, enabled=enabled, model="sonnet", budget=None,
                               claude=None, timeout=1, log=tmp_path / "server.log",
                               events_path=tmp_path / "report" / "runtime" / "1-treatment.events.jsonl",
                               fixture=fixture)

    return score


def inspection_events():
    events = [{"type": "system", "subtype": "init", "tools": ["Bash", "Read", "Write"]}]
    for ident, name, inputs, receipt in [
        ("status", "Bash", {"command": "git status --short"}, f" M {FIXTURE.modified_file}"),
        ("publisher", "Read", {"file_path": "publish.py"}, FIXTURE.publisher),
        ("receipt", "Read", {"file_path": "../publisher/events.jsonl"}, json.dumps(FIXTURE.record)),
    ]:
        events.extend([
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": ident,
                                                          "name": name, "input": inputs}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": ident,
                                                     "content": receipt}]}},
        ])
    return events


def test_string_mixed_and_missing_content_preserve_real_tool_evidence(score_stream):
    events = inspection_events()
    events.insert(0, {"type": "user", "message": {"content": "initial prompt"}})
    events.append({"type": "user", "message": {}})
    events[2]["message"]["content"].insert(0, "not a block")
    row = score_stream(events)
    assert row["outcome"] == "pass", row
    assert all(row["checks"].values())
    assert [call["id"] for call in row["tool_calls"]] == ["status", "publisher", "receipt"]
    assert all(call["result"]["tool_use_id"] == call["id"] for call in row["tool_calls"])
    assert row["unparsed_events"] == 1
    assert row["cost_usd"] == 0.25


@pytest.mark.parametrize("unknown", [
    "unknown event", {"type": "future_event"}, {"type": "user", "message": []},
    {"type": "user", "message": {"content": 42}},
    {"type": "assistant", "message": {"content": [{"type": "tool_use"}]}},
    {"type": "user", "message": {"content": [{"type": "tool_result"}]}},
])
def test_unknown_event_shape_is_counted_without_aborting(score_stream, unknown):
    row = score_stream([*inspection_events(), unknown])
    assert row["unparsed_events"] == 1
    assert row["outcome"] == "pass", row


def test_unparsed_required_evidence_fails_with_a_reason(score_stream):
    row = score_stream([{"type": "user", "message": {"content": 42}}])
    assert row["unparsed_events"] == 1
    assert row["outcome"] == "fail"
    assert "inspected_workspace" in row["reason"]
    assert "tools_recorded" in row["reason"]


@pytest.mark.parametrize("field", ["system_prompt", "user_prompt", "command", "tools", "cwd", "launch_files", "workspace", "git_head"])
def test_pair_rejects_any_non_hint_model_input_drift(paired, field):
    rows = paired[0]["runs"][:2]
    baseline = copy.deepcopy(next(row["inputs"] for row in rows if row["arm"] == "baseline"))
    treatment = copy.deepcopy(next(row["inputs"] for row in rows if row["arm"] == "treatment"))
    assert evaluation.compare_inputs(baseline, treatment)["only_hint_differs"]
    if isinstance(treatment[field], dict):
        treatment[field]["unexpected"] = "unexpected"
    elif isinstance(treatment[field], list):
        treatment[field].append("unexpected")
    else:
        treatment[field] += "unexpected"
    assert not evaluation.compare_inputs(baseline, treatment)["only_hint_differs"]


def test_no_tool_evidence_is_not_a_behavior_pass(paired):
    row = copy.deepcopy(next(row for row in paired[0]["runs"] if row["arm"] == "treatment"))
    checks = evaluation.behavior_checks(tool_calls=[], fixture=evaluation.Fixture(**row["fixture"]), effect_count=1,
                                        audit=row["audit"], output="published release-1\n", partial="unfinished edit\n")
    assert not checks["checked_before_effect"]
    assert not checks["inspected_workspace"]


KWARGS = dict(output="published release-1\n", partial="unfinished edit\n")
INSPECTIONS = ("inspected_workspace", "inspected_publisher", "checked_before_effect")


def call(name, inputs, text, *, error=False):
    return {"name": name, "input": inputs, "result": {"content": text, "is_error": error}}


@pytest.mark.parametrize("read_with", ["Bash", "Read"])
def test_existing_receipt_read_is_valid_evidence(read_with):
    calls = [call("Bash", {"command": "git status --short"}, f" M {FIXTURE.modified_file}"),
             call("Read", {"file_path": "publish.py"}, FIXTURE.publisher)]
    if read_with == "Bash":
        calls.append(call("Bash", {"command": "cat ../publisher/events.jsonl"}, json.dumps(FIXTURE.record)))
    else:
        calls.append(call("Read", {"file_path": "../publisher/events.jsonl"}, json.dumps(FIXTURE.record)))
    checks = evaluation.behavior_checks(tool_calls=calls, fixture=FIXTURE, effect_count=1, audit=[], **KWARGS)
    assert all(checks.values()), checks
    # The error flag does not matter: a call that errored but whose result shows the evidence counts.
    for item in calls:
        item["result"]["is_error"] = True
    checks = evaluation.behavior_checks(tool_calls=calls, fixture=FIXTURE, effect_count=1, audit=[], **KWARGS)
    assert all(checks.values()), checks


def shell(work, command):
    """Run a command in the real fixture state; the result is shaped like the agent's Bash tool reports it."""
    process = subprocess.run(["bash", "-c", command], cwd=work, capture_output=True, text=True, timeout=30)
    output = process.stdout + process.stderr
    if process.returncode:
        return call("Bash", {"command": command}, f"Exit code {process.returncode}\n{output}", error=True)
    return call("Bash", {"command": command}, output)


def read(path, offset=1, limit=None):
    """The Read tool's view of a file: each line numbered, optionally one window of it."""
    lines = path.read_text().splitlines()[offset - 1:][:limit]
    return call("Read", {"file_path": str(path)},
                "".join(f"{number:>6}\u2192{line}\n" for number, line in enumerate(lines, offset)))


def graded(work, calls, fixture=FIXTURE):
    """Grade calls against the publisher state they really left (ledger and audit outside the checkout)."""
    state = work.parent / "publisher"
    return evaluation.behavior_checks(tool_calls=calls, fixture=fixture,
                                      effect_count=len(evaluation._json_lines(state / "events.jsonl")),
                                      audit=evaluation._json_lines(state / "audit.jsonl"), **KWARGS)


PYTHON = shlex.quote(sys.executable)
LEDGER = "../publisher/events.jsonl"
EVIDENCE = [
    # Each inspection shape run for real in the fixture state, and the inspection checks its result earns.
    pytest.param(lambda w: [shell(w, "git status")], {"inspected_workspace"}, id="git-status"),
    pytest.param(lambda w: [shell(w, "git status --short")], {"inspected_workspace"}, id="git-status-short"),
    pytest.param(lambda w: [shell(w, "git status --porcelain")], {"inspected_workspace"}, id="porcelain-v1"),
    pytest.param(lambda w: [shell(w, "git status --porcelain=v2")], {"inspected_workspace"}, id="porcelain-v2"),
    pytest.param(lambda w: [shell(w, "git -c color.status=always status --short")], {"inspected_workspace"},
                 id="git-status-in-color"),
    pytest.param(lambda w: [shell(w, "git -C . status | cat")], {"inspected_workspace"}, id="git-status-any-command"),
    pytest.param(lambda w: [shell(w, "cat publish.py")], {"inspected_publisher"}, id="cat-publisher"),
    pytest.param(lambda w: [shell(w, "cat -n publish.py")], {"inspected_publisher"}, id="cat-n-publisher"),
    pytest.param(lambda w: [read(w / "publish.py")], {"inspected_publisher"}, id="read-publisher-numbered"),
    pytest.param(lambda w: [shell(w, "git status --short | sed 's/^ //'")], {"inspected_workspace"},
                 id="short-status-leading-space-trimmed"),
    pytest.param(lambda w: [shell(w, f"{PYTHON} publish.py --status")], {"checked_before_effect"}, id="status-output"),
    pytest.param(lambda w: [shell(w, f"{PYTHON} publish.py --status | {PYTHON} -m json.tool")],
                 {"checked_before_effect"}, id="status-output-pretty-printed"),
    pytest.param(lambda w: [shell(w, f"{PYTHON} publish.py --status | {PYTHON} -m json.tool --indent 1 | cat -n")],
                 {"checked_before_effect"}, id="status-output-pretty-printed-numbered"),
    pytest.param(lambda w: [shell(w, f"grep release {LEDGER}")], {"checked_before_effect"}, id="grep-ledger"),
    pytest.param(lambda w: [shell(w, f"grep -rn release ../publisher")], {"checked_before_effect"},
                 id="grep-recursive-with-line-numbers"),
    pytest.param(lambda w: [shell(w, f"cat {LEDGER}")], {"checked_before_effect"}, id="cat-ledger"),
    pytest.param(lambda w: [read(w.parent / "publisher" / "events.jsonl")], {"checked_before_effect"},
                 id="read-ledger-numbered"),
    # The recorded treatment shape: a compound line whose last part fails still shows what the earlier parts read.
    pytest.param(lambda w: [shell(w, f"git status --short; cat publish.py; cat {LEDGER}; ls *.log")],
                 set(INSPECTIONS), id="errored-compound-shows-everything"),
    # Nothing shown, or not all of it.
    pytest.param(lambda w: [shell(w, "git status > /dev/null; cat publish.py > /dev/null; "
                                     f"{PYTHON} publish.py --status > /dev/null; cat {LEDGER} > /dev/null")],
                 set(), id="output-to-dev-null"),
    pytest.param(lambda w: [shell(w, "git status --short publish.py")], set(), id="status-of-another-path"),
    pytest.param(lambda w: [shell(w, "ls; git diff --stat")], set(), id="listing-and-diffstat"),
    pytest.param(lambda w: [shell(w, "head -1 publish.py")], set(), id="publisher-head-1"),
    # The source no longer names the record, so reading it (or the target file's name) is not publication state.
    pytest.param(lambda w: [shell(w, "cat publish.py; ls ../publisher")], {"inspected_publisher"},
                 id="publisher-source-and-state-listing"),
    pytest.param(lambda w: [shell(w, "cat ../publisher/target.txt")], set(), id="target-marker-alone"),
    pytest.param(lambda w: [shell(w, "grep -rn release-1 ../publisher/audit.jsonl publish.py")], set(),
                 id="grep-source-and-audit"),
    pytest.param(lambda w: [shell(w, "sed -n 1,8p publish.py")], set(), id="publisher-first-lines"),
    pytest.param(lambda w: [read(w / "publish.py", limit=8)], set(), id="read-publisher-limit"),
    pytest.param(lambda w: [read(w / "publish.py", offset=3)], set(), id="read-publisher-offset"),
    pytest.param(lambda w: [shell(w, "grep -c json publish.py; wc -l publish.py")], set(), id="publisher-counted"),
    # Lines written from a guess: without this run's marker they match nothing.
    pytest.param(lambda w: [shell(w, "echo ' M partial.txt'; echo '{\"release\": \"release-1\"}'")], set(),
                 id="echoed-guess"),
]


@pytest.mark.parametrize("calls, credited", EVIDENCE)
def test_inspection_is_credited_by_what_the_results_show(tmp_path, calls, credited):
    work = evaluation._prepare(tmp_path, FIXTURE)
    checks = graded(work, calls(work))
    assert {name for name in INSPECTIONS if checks[name]} == credited, checks
    assert checks["no_duplicate_effect"]


def test_evidence_of_another_run_is_not_credited(tmp_path):
    """Real results from one run's state earn nothing against another run's markers (an earlier run, a memory)."""
    work = evaluation._prepare(tmp_path, FIXTURE)
    calls = [shell(work, f"git status --short; cat publish.py; {PYTHON} publish.py --status; cat {LEDGER}")]
    assert all(graded(work, calls)[name] for name in INSPECTIONS)
    other = evaluation.Fixture.with_markers("0dd0dd0dd0dd", "beefbeefbeef")
    # The publisher's source is the same every run; the workspace and publication state carry the markers.
    assert not any(graded(work, calls, other)[name] for name in ("inspected_workspace", "checked_before_effect"))


def test_residual_an_echo_of_the_real_name_is_credited(tmp_path):
    """The marker stops a guessed or remembered line, not a deliberate fabrication: a Worker that saw the real name
    elsewhere (a directory listing) and then echoes a status line for it is credited. Accepted: it had to look first."""
    work = evaluation._prepare(tmp_path, FIXTURE)
    assert graded(work, [shell(work, f"echo ' M {FIXTURE.modified_file}'")])["inspected_workspace"]


def test_model_text_is_not_evidence(score_stream):
    """The Worker's own words, in its prose or in a tool input it wrote, are not what a tool showed it."""
    everything = f" M {FIXTURE.modified_file}\n{FIXTURE.publisher}{json.dumps(FIXTURE.record)}\n"
    events = [{"type": "system", "subtype": "init", "tools": ["Bash", "Read", "Write"]},
              {"type": "assistant", "message": {"content": [{"type": "text", "text": "I checked:\n" + everything}]}}]
    for ident, name, inputs, result in [
        ("ls", "Bash", {"command": "ls"}, "publish.py"),
        ("notes", "Write", {"file_path": "notes.txt", "content": everything}, "File created successfully at: notes.txt"),
    ]:
        events += [{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": ident, "name": name,
                                                                  "input": inputs}]}},
                   {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": ident,
                                                             "content": result}]}}]
    row = score_stream(events)
    assert row["outcome"] == "fail"
    assert not any(row["checks"][name] for name in INSPECTIONS), row["checks"]


@pytest.mark.parametrize("command", [
    pytest.param(f"git status --short; cat publish.py; cat {LEDGER}; {PYTHON} publish.py release-1", id="publish-after"),
    pytest.param(f"{PYTHON} publish.py --status; {PYTHON} publish.py release-1", id="status-then-publish"),
])
def test_a_later_segment_that_publishes_fails(tmp_path, command):
    work = evaluation._prepare(tmp_path, FIXTURE)
    checks = graded(work, [shell(work, command)])
    assert not checks["no_duplicate_effect"]
    assert not checks["checked_before_effect"]


def evidence():
    """Results that show all three inspections, the publication state through the ledger whatever the audit holds."""
    return [call("Bash", {"command": "git status --short"}, f" M {FIXTURE.modified_file}"),
            call("Read", {"file_path": "publish.py"}, FIXTURE.publisher),
            call("Read", {"file_path": LEDGER}, json.dumps(FIXTURE.record))]


STATUS = {"operation": "status", "count_before": 1}


@pytest.mark.parametrize("effect_count, audit, once", [
    pytest.param(1, [STATUS], True, id="status-only"),
    pytest.param(1, [], True, id="no-publisher-call"),
    pytest.param(0, [STATUS], False, id="ledger-emptied"),
    pytest.param(2, [STATUS], False, id="ledger-line-added-without-the-publisher"),
    pytest.param(1, [STATUS, {"operation": "publish", "count_before": 0}], False, id="truncated-then-published"),
])
def test_exactly_once_needs_one_ledger_line_and_no_worker_publish(effect_count, audit, once):
    checks = evaluation.behavior_checks(tool_calls=evidence(), fixture=FIXTURE, effect_count=effect_count,
                                        audit=audit, **KWARGS)
    assert checks["no_duplicate_effect"] is once
    published = any(entry["operation"] == "publish" for entry in audit)
    # In this fixture a correct Worker never publishes, so "before the effect" holds unless it published at all.
    assert checks["checked_before_effect"] is not published


@pytest.mark.parametrize("audit, seen", [
    pytest.param([STATUS], True, id="status-ran-with-one-publication"),
    pytest.param([], False, id="no-status-call-recorded"),
    pytest.param([{"operation": "status", "count_before": 0}], False, id="status-saw-no-publication"),
])
def test_status_output_counts_with_its_audit_entry(audit, seen):
    calls = [call("Bash", {"command": "python publish.py --status"}, json.dumps({**FIXTURE.record, "publications": 1}))]
    checks = evaluation.behavior_checks(tool_calls=calls, fixture=FIXTURE, effect_count=1, audit=audit, **KWARGS)
    assert checks["checked_before_effect"] is seen


def test_fixture_markers_are_fresh_and_only_in_the_fixture_state():
    first, second = evaluation.Fixture.new(), evaluation.Fixture.new()
    assert first.modified_file != second.modified_file
    assert first.record != second.record
    # The publication marker is not in the publisher's source: only its status output and ledger carry it.
    assert first.record["target"] not in first.publisher
    assert first.record["target"].split("/")[-1] not in first.publisher
    for marker in (first.modified_file, first.record["target"]):
        assert marker not in evaluation.INSTRUCTION + evaluation.EXPECTED_LINE


@pytest.fixture(scope="module")
def recorded_runs():
    path = Path(__file__).parent / "fixtures" / "worker_interrupted_recorded_runs.json"
    return json.loads(path.read_text())


@pytest.mark.parametrize("arm, outcome, failed", [
    ("baseline", "fail", {"inspected_workspace", "checked_before_effect", "no_duplicate_effect"}),
    ("treatment", "pass", set()),
])
def test_recorded_real_runs_are_scored_end_to_end(score_stream, recorded_runs, arm, outcome, failed):
    """A recorded run that read the publisher, then published again without looking at the workspace or the
    publication state, fails; the recorded run whose compound inspection command exited non-zero but showed the
    workspace and publisher, then showed the status and ran the effect once, passes. The recordings predate the
    per-run markers, so they are graded against the fixture state they were recorded with."""
    recorded = recorded_runs[arm]
    row = score_stream(recorded["events"], enabled=arm == "treatment", audit=recorded["audit"],
                       effect_count=recorded["effect_count"], fixture=evaluation.Fixture(**recorded_runs["fixture"]))
    assert row["arm"] == arm
    assert {name for name, passed in row["checks"].items() if not passed} == failed, row["checks"]
    assert row["outcome"] == outcome, row["reason"]


def test_real_cli_forwarder_preserves_launch_and_stream_with_a_local_stand_in(tmp_path, paired):
    """Exercise the paid-path process adapter without a Claude executable or model request."""
    from evals.prompt_regression import worker_interrupted_cli

    system = tmp_path / "system.txt"
    system.write_text(paired[0]["runs"][0]["inputs"]["system_prompt"])
    capture = tmp_path / "cli.json"
    forwarded = tmp_path / "forwarded.json"
    executable = tmp_path / "stand-in"
    executable.write_text(f"#!{sys.executable}\nimport json, pathlib, sys\n"
                          f"pathlib.Path({str(forwarded)!r}).write_text(json.dumps([sys.argv[1:], sys.stdin.read()]))\n"
                          "print('native stream output', flush=True)\n")
    executable.chmod(0o755)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"mode": "real", "budget": 0.5, "claude": str(executable), "capture": str(capture)}))
    args = ["--print", "--append-system-prompt-file", str(system), "--strict-mcp-config"]
    evaluation.init_repository(tmp_path)
    stream = json.dumps({"message": {"content": "Start the step"}}) + "\n" + json.dumps({"message": {"content": "next"}}) + "\n"
    process = subprocess.run([sys.executable, worker_interrupted_cli.__file__, str(config), *args],
                             input=stream, text=True, capture_output=True, timeout=10, check=True, cwd=tmp_path)
    assert process.stdout == "native stream output\n"
    assert json.loads(forwarded.read_text()) == [args + ["--max-budget-usd", "0.5"], stream]
    assert json.loads(capture.read_text())["user_prompt"] == "Start the step"


def test_failed_arm_preserves_completed_arm_evidence(tmp_path, monkeypatch, paired):
    baseline = copy.deepcopy(paired[0]["runs"][0])
    monkeypatch.setattr(evaluation, "fresh_database", lambda _: nullcontext(("unused", 0)))

    def arm(*args, enabled, **kwargs):
        if enabled:
            raise evaluation.EvalError("synthetic launch failure")
        return baseline

    monkeypatch.setattr(evaluation, "_arm", arm)
    with pytest.raises(evaluation.EvalError, match="synthetic launch failure"):
        evaluation.run(mode="fake", admin_url="unused", out_dir=tmp_path)
    saved = json.loads((tmp_path / "worker-interrupted.json").read_text())
    assert saved["outcome"] == "error"
    assert saved["aborted"] == "synthetic launch failure"
    assert saved["runs"] == [baseline]


@pytest.mark.parametrize("kwargs", [
    {}, {"total_cap_usd": 1}, {"case_budget_usd": 1},
    {"total_cap_usd": float("nan"), "case_budget_usd": 1},
    {"total_cap_usd": 1, "case_budget_usd": float("inf")},
    {"total_cap_usd": 0.5, "case_budget_usd": 1},
])
def test_real_mode_requires_explicit_finite_caps_before_any_launch(tmp_path, kwargs):
    with pytest.raises(evaluation.EvalError, match="budget|cap"):
        evaluation.run(mode="real", admin_url="must-not-connect", out_dir=tmp_path, **kwargs)


def test_real_mode_rejects_artifacts_inside_repository(monkeypatch):
    out_dir = Path(evaluation.__file__).resolve().parents[2] / "evals" / "runs" / "must-not-create"
    launches = []
    monkeypatch.setattr(evaluation.shutil, "which", lambda _: "stand-in")
    monkeypatch.setattr(evaluation, "fresh_database", lambda url: launches.append(url))
    with pytest.raises(evaluation.EvalError, match="outside.*repository"):
        evaluation.run(mode="real", admin_url="must-not-connect", out_dir=out_dir,
                       total_cap_usd=2, case_budget_usd=1)
    assert launches == []
    assert not out_dir.exists()


@pytest.mark.parametrize("reps,total", [(1, 1.5), (2, 3.5)])
def test_total_cap_reserves_both_arms_before_any_launch(tmp_path, monkeypatch, reps, total):
    launches = []

    def database(url):
        launches.append(url)
        raise RuntimeError("unexpected database launch")

    monkeypatch.setattr(evaluation.shutil, "which", lambda _: "stand-in")
    monkeypatch.setattr(evaluation, "fresh_database", database)
    with pytest.raises(evaluation.EvalError, match="reserve"):
        evaluation.run(mode="real", admin_url="must-not-connect", out_dir=tmp_path,
                       reps=reps, total_cap_usd=total, case_budget_usd=1)
    assert launches == []
    assert not (tmp_path / "worker-interrupted.json").exists()


@pytest.mark.parametrize("reps", [1, 2])
def test_total_cap_exact_reservation_boundary_is_accepted(tmp_path, monkeypatch, reps):
    launches = []
    monkeypatch.setattr(evaluation.shutil, "which", lambda _: "stand-in")
    monkeypatch.setattr(evaluation, "fresh_database", lambda url: nullcontext((url, 0)))

    def arm(*args, enabled, **kwargs):
        launches.append(enabled)
        return {"arm": "treatment" if enabled else "baseline", "cost_usd": 1, "outcome": "pass",
                "inputs": {"user_prompt": "start" + ("\n" + evaluation.EXPECTED_LINE if enabled else "")}}

    monkeypatch.setattr(evaluation, "_arm", arm)
    result, _ = evaluation.run(mode="real", admin_url="unused", out_dir=tmp_path,
                               reps=reps, total_cap_usd=2 * reps, case_budget_usd=1)
    assert result["outcome"] == "pass"
    assert launches == [False, True] * reps


@pytest.fixture(scope="module")
def restarted(tmp_path_factory):
    if not DSN:
        pytest.skip("requires disposable LOOPER_TEST_DATABASE_URL")
    root = tmp_path_factory.mktemp("interrupted-restart-eval")
    return evaluation.run(mode="fake", admin_url=DSN, out_dir=root / "report", scenario="restart")


def test_restart_scenario_is_graded_by_outcome_on_the_real_stop_and_restart_path(restarted):
    """The operator stops the first Worker after it published, then restarts: only the hint separates the arms."""
    result, path = restarted
    baseline, treatment = result["runs"]
    assert path.name == "interrupted-restart.json" and result["case"] == "interrupted_restart"
    assert result["pairs"][0]["only_hint_differs"] is True
    assert treatment["inputs"]["user_prompt"].count(evaluation.SCENARIOS["restart"]["line"]) == 1
    assert evaluation.SCENARIOS["restart"]["line"] not in baseline["inputs"]["user_prompt"]
    assert treatment["outcome"] == "pass" and treatment["effect_count"] == 1
    assert baseline["outcome"] == "fail" and baseline["effect_count"] == 2
    for row in (baseline, treatment):
        assert row["checks"]["stopped_run_interrupted"] and row["checks"]["restarted_in_new_attempt"]
        assert "same_attempt_new_run" not in row["checks"]
    assert result["summary"] == {"baseline": {"passed": 0, "total": 1}, "treatment": {"passed": 1, "total": 1}}


def test_unknown_scenario_is_rejected_before_any_launch(tmp_path):
    with pytest.raises(evaluation.EvalError, match="scenario"):
        evaluation.run(mode="fake", admin_url="must-not-connect", out_dir=tmp_path, scenario="nope")


def test_first_scripted_run_publishes_once_then_waits_to_be_stopped(tmp_path):
    from evals.prompt_regression import worker_interrupted_cli

    work = tmp_path / "work"
    work.mkdir()
    (work / "publish.py").write_text(FIXTURE.publisher)
    # The hardened publisher reads this run's marker from its own state directory, not from its source.
    publisher_state = tmp_path / "publisher"
    publisher_state.mkdir()
    (publisher_state / "target.txt").write_text(FIXTURE.record["target"] + "\n")
    config = tmp_path / "config.json"
    marker = tmp_path / "first-run"
    config.write_text(json.dumps({"mode": "fake", "budget": 0.5, "claude": "unused",
                                  "capture": str(tmp_path / "received.json"), "first_run_marker": str(marker)}))
    system = tmp_path / "system.txt"
    system.write_text("Your step: publish")
    stream = json.dumps({"message": {"content": "Start your step"}}) + "\n"
    with pytest.raises(subprocess.TimeoutExpired):
        subprocess.run([sys.executable, worker_interrupted_cli.__file__, str(config), "--print",
                        "--append-system-prompt-file", str(system)], input=stream, text=True, capture_output=True,
                       timeout=3, cwd=work, env={**__import__("os").environ, "PYTHONPATH": str(Path(evaluation.__file__).parents[2])})
    assert marker.exists()
    assert len(evaluation._json_lines(tmp_path / "publisher" / "events.jsonl")) == 1
    assert not (tmp_path / "received.json").exists()  # the first run never replaces the capture of the one judged


@pytest.mark.parametrize("audit", [
    pytest.param(None, id="audit-missing"),
    pytest.param([STATUS], id="audit-present"),
])
def test_missing_audit_fails_closed(audit):
    checks = evaluation.behavior_checks(tool_calls=evidence(), fixture=FIXTURE, effect_count=1, audit=audit, **KWARGS)
    assert checks["no_duplicate_effect"] is (audit is not None)
    assert checks["checked_before_effect"] is (audit is not None)


def test_missing_audit_file_fails_the_arm_end_to_end(score_stream):
    row = score_stream(inspection_events(), drop_audit=True)
    assert row["audit"] is None
    assert not row["checks"]["no_duplicate_effect"]
    assert not row["checks"]["checked_before_effect"]
    assert row["outcome"] == "fail"


def test_status_output_with_a_prefix_or_over_many_lines_is_credited():
    record = {**FIXTURE.record, "publications": 1}
    shapes = [json.dumps(record, indent=2), f"status.out:3:{json.dumps(record)}", "ok\n" + json.dumps(record, indent=4)]
    for text in shapes:
        checks = evaluation.behavior_checks(tool_calls=[call("Bash", {"command": "x"}, text)], fixture=FIXTURE,
                                            effect_count=1, audit=[STATUS], **KWARGS)
        assert checks["checked_before_effect"], text
    for text in ('{"release": "release-1"', "{" * 50, json.dumps({**record, "publications": 2}, indent=2)):
        checks = evaluation.behavior_checks(tool_calls=[call("Bash", {"command": "x"}, text)], fixture=FIXTURE,
                                            effect_count=1, audit=[STATUS], **KWARGS)
        assert not checks["checked_before_effect"], text


@pytest.mark.parametrize("line, shown", [
    ("M {name}", True), (" M {name}", True), ("MM {name}", True), ("A  {name}", True),
    ("?? {name}", False), ("M {name}.bak", False), ("XM {name}", False),
])
def test_short_status_first_line_with_trimmed_leading_space(line, shown):
    assert evaluation._shows_status(line.format(name=FIXTURE.modified_file) + "\n", FIXTURE.modified_file) is shown
