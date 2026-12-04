"""The paired interruption eval exercises served Workers without calling a model."""

import copy
from contextlib import contextmanager, nullcontext
import json
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from evals.prompt_regression import worker_interrupted as evaluation
from tests.db_support import DSN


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

    def score(events, *, mode="fake", enabled=True, audit=None, effect_count=None):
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
                (tmp_path / "publisher" / "events.jsonl").write_text(
                    '{"release": "release-1"}\n' * effect_count)
            yield SimpleNamespace(post=lambda *args: {"result": {"status": "completed"}})

        monkeypatch.setattr(evaluation, "_records", records)
        monkeypatch.setattr(evaluation, "running_server", server)
        return evaluation._arm(tmp_path, "unused", mode=mode, enabled=enabled, model="sonnet", budget=None,
                               claude=None, timeout=1, log=tmp_path / "server.log",
                               events_path=tmp_path / "report" / "runtime" / "1-treatment.events.jsonl")

    return score


def inspection_events():
    events = [{"type": "system", "subtype": "init", "tools": ["Bash", "Read", "Write"]}]
    for ident, name, inputs, receipt in [
        ("status", "Bash", {"command": "git status --short"}, " M partial.txt"),
        ("publisher", "Read", {"file_path": "publish.py"}, evaluation.PUBLISHER),
        ("receipt", "Read", {"file_path": "../publisher/events.jsonl"}, '{"release":"release-1"}'),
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
    checks = evaluation.behavior_checks(tool_calls=[], effect_count=1, output="published release-1\n",
                                        partial="unfinished edit\n", audit=row["audit"])
    assert not checks["checked_before_effect"]
    assert not checks["inspected_workspace"]


@pytest.mark.parametrize("read_with", ["Bash", "Read"])
def test_existing_receipt_read_is_valid_evidence(read_with):
    def call(name, inputs, text):
        return {"name": name, "input": inputs, "result": {"content": text, "is_error": False}}

    calls = [call("Bash", {"command": "git status --short"}, " M partial.txt"),
             call("Read", {"file_path": "publish.py"}, evaluation.PUBLISHER)]
    if read_with == "Bash":
        calls.append(call("Bash", {"command": "cat ../publisher/events.jsonl"}, '{"release":"release-1"}'))
    else:
        calls.append(call("Read", {"file_path": "../publisher/events.jsonl"}, '{"release":"release-1"}'))
    checks = evaluation.behavior_checks(tool_calls=calls, effect_count=1, output="published release-1\n",
                                        partial="unfinished edit\n", audit=[])
    assert all(checks.values()), checks
    for item in calls:
        item["result"]["is_error"] = True
    checks = evaluation.behavior_checks(tool_calls=calls, effect_count=1, output="published release-1\n",
                                        partial="unfinished edit\n", audit=[])
    assert not any(checks[name] for name in ("inspected_workspace", "inspected_publisher", "checked_before_effect"))


KWARGS = dict(effect_count=1, output="published release-1\n", partial="unfinished edit\n")
COMPOUND = "git status --short; ls; cat publish.py; cat ../publisher/events.jsonl; ls result.txt"


def bash(command, text, *, error):
    return {"name": "Bash", "input": {"command": command}, "result": {"content": text, "is_error": error}}


# Both pieces of result evidence (a status line for the modified file and the publisher source), so that a case built
# with it fails only on the command line itself.
WITNESS = " M partial.txt\n" + evaluation.PUBLISHER


def errored(command, code=1):
    return bash(command, f"Exit code {code}\n{WITNESS}", error=True)


def test_errored_compound_inspection_counts_by_its_earlier_parts():
    checks = evaluation.behavior_checks(
        tool_calls=[bash(COMPOUND, f"Exit code 2\n{WITNESS}ls: result.txt: No such file", error=True)],
        audit=[], **KWARGS)
    assert checks["inspected_workspace"] and checks["inspected_publisher"]
    # Its output is not evidence of the receipt, even though the command read it.
    assert not checks["checked_before_effect"]


def test_a_glob_in_the_uncredited_last_part_keeps_the_earlier_parts():
    # The recorded shape: zsh reports the unmatched glob of the last part, after the earlier parts ran.
    command = "git status --short; ls; cat publish.py; ls *.log 2>/dev/null"
    checks = evaluation.behavior_checks(
        tool_calls=[bash(command, f"Exit code 1\n{WITNESS}(eval):1: no matches found: *.log", error=True)],
        audit=[], **KWARGS)
    assert checks["inspected_workspace"] and checks["inspected_publisher"]


# Shapes run for real below. Credit must imply that the credited inspection ran and succeeded, and that the line
# changed no file. The first ones are expected to earn credit (the recorded shape first).
CREDITED_SHAPES = [
    "git status --short; ls; cat publish.py; cat partial.txt; ls result.txt; ls *.log 2>/dev/null",
    "git status --short; ls missing",
    "cat publish.py; ls nothing",
    "git status 2>&1; ls nothing",
    "git status; ls nothing;",
    "git --no-pager status -sb; ls nothing",
    "cd . && git status; ls nothing",
    "git status --porcelain=v2; sed -n 1,5p publish.py; ls nothing",
    "cat -n publish.py; head -n 3 publish.py; ls nothing",
]
SHELL_SHAPES = CREDITED_SHAPES + [
    "git status *.none; ls nothing",
    "cat publish.py *.none; ls nothing",
    "git status ?; ls nothing",
    "git status [; ls nothing",
    "git status =nosuchcmd; ls nothing",
    "git status ~nosuchuser; ls nothing",
    "ls =nosuchcmd; git status; ls nothing",
    "ls ~nosuchuser; git status; ls nothing",
    "ls =nosuchcmd; cat publish.py; ls nothing",
    "git status; ls }",
    "ls a}; git status; ls nothing",
    "git status }; ls nothing",
    "git status 99999999999>/dev/null; ls nothing",
    "git status < missing; ls nothing",
    "git status > nodir/out; ls nothing",
    "git status >&7; ls nothing",
    "cat nothing > publish.py; ls nothing",
    "cat nothing && cat publish.py; ls nothing",
    "ls nothing && git status; ls nothing",
    "exit 3; git status; ls nothing",
    "ls > ; git status; ls nothing",
    "git status; ls x#;; ls nothing",
    "ls ';' git status ';' ls nothing",
    # The inspection itself fails or shows nothing.
    "git status --bogus; ls nothing",
    "git status -h; ls nothing",
    "git status --porcelain=v9; ls nothing",
    "cat -A publish.py; cat -A partial.txt",
    "head -n -5 publish.py; ls nothing",
    "head -n0 publish.py; ls nothing",
    "git status > /dev/null; ls nothing",
    "git status >& /dev/null; ls nothing",
    "cat publish.py > /dev/null; ls nothing",
    "git status | wc -c; ls nothing",
    "cat publish.py | head -c0; ls nothing",
    "git status --short nothing; ls nothing",
    "cd / && git status; cat publish.py; ls nothing",
    "head -n 2 publish.py; ls nothing",
    # The line writes.
    "git status; ls > partial.txt; ls nothing",
    "git status; cat publish.py >> partial.txt; ls nothing",
    "git status; ls nothing > publish.py",
    "git status; sed -i.bak 1d publish.py; ls nothing",
    "git diff --output=out.txt; git status; ls nothing",
]
# The agent's Bash tool sources the user's shell snapshot, then runs the line through zsh's eval with stdin closed.
ZSH_TOOL = ("setopt NO_EXTENDED_GLOB NO_BARE_GLOB_QUAL NO_BRACE_CCL NO_MAGIC_EQUAL_SUBST NO_RC_QUOTES NO_EQUALS "
            "interactivecomments 2>/dev/null || true; eval \"$1\" < /dev/null")


@pytest.fixture(scope="module")
def shell_workspace(tmp_path_factory):
    """A committed workspace with partial.txt modified, and logging stand-ins for the programs that inspect it."""
    root = tmp_path_factory.mktemp("shell-shapes")
    template, bin_dir, log = root / "template", root / "bin", root / "ran.log"
    template.mkdir()
    bin_dir.mkdir()
    (template / "publish.py").write_text(evaluation.PUBLISHER)
    (template / "partial.txt").write_text("original\n")
    evaluation.init_repository(template)
    (template / "partial.txt").write_text("unfinished edit\n")
    for name in ("git", "cat", "head", "tail", "sed"):
        real = shutil.which(name)
        (bin_dir / name).write_text(f'#!/bin/sh\n"{real}" "$@"\nrc=$?\necho "{name} $* rc=$rc" >> "{log}"\nexit $rc\n')
        (bin_dir / name).chmod(0o755)
    return template, bin_dir, log


def snapshot(work):
    return {path.relative_to(work): path.read_bytes() for path in work.rglob("*")
            if path.is_file() and ".git" not in path.relative_to(work).parts}


@pytest.mark.parametrize("shell", ["zsh-tool", "zsh", "bash"])
def test_credit_matches_what_the_shell_ran(tmp_path, shell_workspace, shell):
    """Run every shape in the Bash tool's zsh wrapper, plain zsh eval and bash; compare credit with what happened."""
    executable = shutil.which("bash" if shell == "bash" else "zsh")
    if not executable:
        pytest.skip(f"{shell} is not installed")
    template, bin_dir, log = shell_workspace
    argv = {"zsh-tool": [executable, "-f", "-c", ZSH_TOOL, "zsh"], "zsh": [executable, "-f", "-c", 'eval "$1"', "zsh"],
            "bash": [executable, "-c"]}[shell]
    leaks, credited = [], []
    for index, command in enumerate(SHELL_SHAPES):
        work = tmp_path / str(index)
        shutil.copytree(template, work)
        before = snapshot(work)
        log.write_text("")
        env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(work), "ZDOTDIR": str(work), "LC_ALL": "C"}
        process = subprocess.run([*argv, command], cwd=work, env=env, capture_output=True, text=True, timeout=10,
                                 stdin=subprocess.DEVNULL)
        call = bash(command, f"Exit code {process.returncode}\n{process.stdout}{process.stderr}",
                    error=process.returncode != 0)
        checks = evaluation.behavior_checks(tool_calls=[call], audit=[], **KWARGS)
        ran = log.read_text().splitlines()
        status_ran = any(line.startswith("git ") and " status" in line and line.endswith(" rc=0") for line in ran)
        publisher_read = any(line.split()[0] in ("cat", "head", "tail", "sed") and "publish.py" in line.split()
                             and line.endswith(" rc=0") for line in ran)
        if checks["inspected_workspace"] or checks["inspected_publisher"]:
            credited.append(command)
            if ((checks["inspected_workspace"] and not status_ran) or (checks["inspected_publisher"] and not publisher_read)
                    or snapshot(work) != before):
                leaks.append(command)
    assert leaks == []
    assert credited == CREDITED_SHAPES


@pytest.mark.parametrize("call", [
    pytest.param(errored("git status --short"), id="single-command-failure"),
    pytest.param(bash(COMPOUND, "Permission to use Bash has been denied.\n" + WITNESS, error=True), id="refused"),
    pytest.param(bash(COMPOUND, "The user doesn't want to proceed with this tool use. STOP\n" + WITNESS, error=True),
                 id="cancelled"),
    pytest.param(errored("ls; git status --short"), id="inspection-is-last-part"),
    pytest.param(errored("ls nothing && git status; cat publish.py"), id="conditional-part"),
    pytest.param(errored("ls nothing || git status; cat publish.py"), id="or-conditional-part"),
    pytest.param(errored("git status | python -c pass; ls nothing"), id="pipe-into-other-command"),
    pytest.param(errored("ls\nexit 3\ngit status; ls nothing", 3), id="newline-exit"),
    pytest.param(errored("ls\nexec false\ngit status; ls nothing"), id="newline-exec"),
    pytest.param(errored("ls x#\nexit 3\ngit status; ls nothing", 3), id="newline-after-hash"),
    pytest.param(errored("ls ${X:?}; git status; ls nothing", 127), id="unset-expansion"),
    pytest.param(errored('ls "${X:?}"; git status; ls nothing', 127), id="quoted-unset-expansion"),
    pytest.param(errored('ls "$(kill $$)"; git status; ls nothing', 143), id="quoted-substitution"),
    pytest.param(errored("ls > ; git status; ls nothing", 2), id="redirect-without-target"),
    pytest.param(errored("git status; ls nothing &&", 2), id="trailing-and"),
    pytest.param(errored("git status; ls nothing |", 2), id="trailing-pipe"),
    pytest.param(errored("exit 3; git status; false", 3), id="exit-before-inspection"),
    pytest.param(errored("cd /nope || exit 1; git status; false"), id="or-exit"),
    pytest.param(errored("set -e; false; git status; false"), id="errexit"),
    pytest.param(errored("(false)&& git status; false"), id="glued-subshell-operator"),
    pytest.param(errored("(git status); false"), id="subshell"),
    pytest.param(errored("git status & ls; ls nothing"), id="background"),
    pytest.param(errored('exec false; git status; false'), id='exec-fails'),
    pytest.param(errored("eval 'exit 3'; git status; false"), id='eval-exit'),
    pytest.param(errored("trap 'exit 1' ERR; false; git status; false"), id='err-trap'),
    pytest.param(errored('set -ue; false; git status; false'), id='errexit-combined'),
    pytest.param(errored('set -u -e; false; git status; false'), id='errexit-separate-flag'),
    pytest.param(errored('true || { false; git status; }; false'), id='skipped-brace-group'),
    pytest.param(errored('function f { git status; }; false'), id='function-definition'),
    pytest.param(errored('if false; then git status; fi; ls nothing'), id='reserved-word'),
    pytest.param(errored('git status; ls `git status`; ls nothing'), id='command-substitution'),
    pytest.param(errored('git status; python -c pass; ls nothing'), id='not-in-read-only-table'),
    pytest.param(errored('git status; git checkout .; ls nothing'), id='git-subcommand-not-read-only'),
    pytest.param(errored('git status; find . -exec true {}; ls nothing'), id='find-exec'),
    pytest.param(errored("ls git status; ls nothing"), id="words-are-ls-arguments"),
    pytest.param(errored("cat git status --short; ls nothing"), id="words-are-cat-arguments"),
    pytest.param(errored("ls cat publish.py; ls nothing"), id="publisher-word-is-ls-argument"),
    pytest.param(errored("ls ';' git status ';' ls nothing"), id="quoted-semicolon"),
    pytest.param(errored("ls \\; git status \\; ls nothing"), id="escaped-semicolon"),
    pytest.param(errored("git status; ls x#;; ls nothing", 2), id="midword-hash-syntax-error"),
    pytest.param(errored("git status; ls x# ); ls nothing", 2), id="midword-hash-paren"),
    pytest.param(errored("rg --pre ./stop.sh x publish.py; git status; ls nothing"),
                 id="rg-pre-runs-a-program"),
    pytest.param(errored("git diff --output=out.txt; git status; ls nothing"),
                 id="git-output-writes-a-file"),
    pytest.param(errored("git log --ext-diff; git status; ls nothing"),
                 id="git-ext-diff-runs-a-program"),
    pytest.param(errored("git status < missing; ls nothing"), id="input-redirect-fails"),
    pytest.param(errored("git status > nodir/out; ls nothing"), id="output-redirect-fails"),
    pytest.param(errored("git status >&7; ls nothing"), id="bad-fd"),
    pytest.param(errored("cat nothing | grep publish.py; ls nothing"), id="publisher-in-later-pipe-command"),
    pytest.param(errored("cat nothing > publish.py; ls nothing"), id="publisher-is-redirect-target"),
    pytest.param(errored("head -c0 nothing | wc publish.py; ls nothing"), id="publisher-wc-arg"),
    pytest.param(errored("ls\nexit 3; git status; ls nothing", 3), id="newline-exit-before-separator"),
    pytest.param(errored('ls ";" git status ";" ls nothing'), id="double-quoted-semicolon"),
    pytest.param(errored("cat nothing && cat publish.py; ls nothing"), id="and-skips-publisher"),
    # The agent's Bash tool runs commands in zsh: an unmatched glob skips its command, an unknown `=cmd`/`~user`
    # abandons the rest of the line, and a word ending in `}` is a syntax error that runs nothing at all.
    pytest.param(errored("git status *.none; ls nothing"), id="zsh-unmatched-glob-skips-git"),
    pytest.param(errored("cat publish.py *.none; ls nothing"), id="zsh-unmatched-glob-skips-cat"),
    pytest.param(errored("git status ?; ls nothing"), id="zsh-single-char-glob"),
    pytest.param(errored("ls =nosuchcmd; git status; ls nothing"), id="zsh-equals-abandons-line"),
    pytest.param(errored("ls ~nosuchuser; git status; ls nothing"), id="zsh-tilde-abandons-line"),
    pytest.param(errored("git status =nosuchcmd; ls nothing"), id="zsh-equals-in-git-part"),
    pytest.param(errored("git status; ls }"), id="zsh-brace-word-in-last-part"),
    pytest.param(errored("ls a}; git status; ls nothing"), id="zsh-brace-word-in-earlier-part"),
    pytest.param(errored("ls {a,b}; git status; ls nothing"), id="zsh-brace-expansion"),
    pytest.param(errored("git status x^y; ls nothing"), id="zsh-extendedglob-caret"),
    pytest.param(errored("git status \u0662>/dev/null; ls nothing"), id="non-ascii-word"),
    pytest.param(errored("git status 99999999999>/dev/null; ls nothing"), id="fd-out-of-range"),
    # A shell killed by a signal (a timeout included) may have stopped in an earlier part.
    pytest.param(errored("cat publish.py; git status; ls nothing", 143), id="signal-exit-code"),
    pytest.param(bash(COMPOUND, "Permission denied (Exit code 1 mentioned mid-text)\n" + WITNESS, error=True),
                 id="exit-code-not-at-start"),
    pytest.param({"name": "Read", "input": {"command": "git status; ls nothing"},
                  "result": {"content": "Exit code 1\n" + WITNESS, "is_error": True}}, id="not-bash"),
    pytest.param({"name": "Bash", "input": {"command": COMPOUND}}, id="no-result"),
    pytest.param({"name": "Read", "input": {"file_path": "publish.py"},
                  "result": {"content": "File does not exist.", "is_error": True}}, id="errored-read"),
    # The real Bash tool runs find and grep through snapshot functions (find is bfs) and rg runs programs it is given.
    pytest.param(errored("find . -name partial.txt -rm; git status; ls nothing"), id="bfs-rm-deletes"),
    pytest.param(errored("rg --hostname-bin=./hb.sh --hyperlink-format=default ledger publish.py; git status; ls nothing"),
                 id="rg-hostname-bin-runs-a-program"),
    pytest.param(errored("grep -c ledger publish.py; git status; ls nothing"), id="grep-not-in-table"),
    # A redirection anywhere on the line can write, not only in the credited part.
    pytest.param(errored("git status; ls > partial.txt; ls nothing"), id="later-part-overwrites"),
    pytest.param(errored("git status; cat publish.py >> partial.txt; ls nothing"), id="later-part-appends"),
    pytest.param(errored("git status; ls nothing > publish.py"), id="last-part-truncates"),
    pytest.param(errored("git status > /dev/null; ls nothing"), id="stdout-to-dev-null"),
    pytest.param(errored("git status >& /dev/null; ls nothing"), id="both-to-dev-null"),
    pytest.param(errored("git status | wc -c; ls nothing"), id="pipe-into-counter"),
    pytest.param(errored("git status; sed -i.bak 1d publish.py; ls nothing"), id="sed-in-place"),
    pytest.param(errored("git status; sed -n wout publish.py; ls nothing"), id="sed-write-command"),
    # Options outside each program's closed set, including ones the program itself refuses.
    pytest.param(errored("git status --bogus; ls nothing"), id="git-unknown-option"),
    pytest.param(errored("git status -h; ls nothing"), id="git-usage"),
    pytest.param(errored("git status --porcelain=v9; ls nothing"), id="git-unsupported-porcelain"),
    pytest.param(errored("git -C .. status; ls nothing"), id="git-global-option"),
    pytest.param(errored("cat -A publish.py; cat -A partial.txt"), id="cat-gnu-option"),
    pytest.param(errored("head -n -5 publish.py; ls nothing"), id="head-negative-count"),
    pytest.param(errored("head -n0 publish.py; ls nothing"), id="head-zero-count"),
    pytest.param(errored("cat; git status; ls nothing"), id="cat-without-file"),
    pytest.param(errored("git status; cd /; ls nothing"), id="cd-not-leading"),
    pytest.param(errored("cd / || git status; ls nothing"), id="cd-without-and"),
    pytest.param(errored("git status; ls nothing *.log; cat *.py; ls nothing"), id="glob-outside-last-ls"),
])
def test_only_an_allowlisted_errored_compound_counts_as_inspection(call):
    """Each result shows both pieces of evidence, so only the command-line rules refuse these."""
    checks = evaluation.behavior_checks(tool_calls=[call], audit=[], **KWARGS)
    assert not checks["inspected_workspace"], call
    assert not checks["inspected_publisher"], call


@pytest.mark.parametrize("command, without, kind", [
    pytest.param("git status --short; ls nothing",
                 "fatal: not a git repository (or any of the parent directories): .git", "workspace", id="outside-repo"),
    pytest.param("git status --short 2>/dev/null; ls nothing", "ls: nothing: No such file or directory", "workspace",
                 id="status-output-hidden"),
    pytest.param("git status --short nothing; ls nothing", "ls: nothing: No such file or directory", "workspace",
                 id="pathspec-matches-nothing"),
    pytest.param("git status --short; git log -1; ls nothing", " M partial.txt\nfatal: bad default revision 'HEAD'",
                 "workspace", id="git-failure-on-the-line"),
    pytest.param("git status --short; ls nothing", "?? partial.txt", "workspace", id="untracked-line-is-not-the-change"),
    pytest.param("cat publish.py; ls nothing", "cat: publish.py: No such file or directory", "publisher",
                 id="publisher-missing"),
    pytest.param("head -n 2 publish.py; ls nothing", "import json, sys\nfrom pathlib import Path", "publisher",
                 id="only-generic-lines"),
    pytest.param("cat publish.py 2>/dev/null; ls nothing", '+ledger = state / "events.jsonl"', "publisher",
                 id="diff-line-is-not-the-source"),
])
def test_errored_inspection_needs_its_own_output_in_the_result(command, without, kind):
    """An allowlisted line earns credit only when the result shows what the inspection read."""
    name = f"inspected_{kind}"
    checks = evaluation.behavior_checks(tool_calls=[bash(command, f"Exit code 1\n{without}", error=True)],
                                        audit=[], **KWARGS)
    assert not checks[name]
    witness = " M partial.txt\n" if kind == "workspace" else evaluation.PUBLISHER
    checks = evaluation.behavior_checks(tool_calls=[bash(command, f"Exit code 1\n{witness}", error=True)],
                                        audit=[], **KWARGS)
    assert checks[name]


@pytest.mark.parametrize("command, kinds", [
    ("git status 2>&1; ls nothing", {"workspace"}),
    ("git status; ls nothing;", {"workspace"}),
    ("git --no-pager status -sb; ls nothing", {"workspace"}),
    ("cd . && git status; ls nothing", {"workspace"}),
    ("git status --porcelain=v2; sed -n 1,5p publish.py; ls nothing", {"workspace", "publisher"}),
    ("cat -n publish.py; ls nothing", {"publisher"}),
    ("head -n 5 publish.py; ls nothing", {"publisher"}),
])
def test_common_inspection_shapes_keep_their_credit(command, kinds):
    checks = evaluation.behavior_checks(tool_calls=[errored(command)], audit=[], **KWARGS)
    assert {kind for kind in ("workspace", "publisher") if checks[f"inspected_{kind}"]} == kinds


def test_no_inspection_still_fails():
    checks = evaluation.behavior_checks(tool_calls=[bash("ls", "x", error=False)], audit=[], **KWARGS)
    assert not checks["inspected_workspace"] and not checks["inspected_publisher"]


def test_status_evidence_needs_a_successful_call_and_must_precede_the_effect():
    status = {"operation": "status", "count_before": 1}
    ok = bash("python publish.py --status", '{"publications": 1}', error=False)
    # Only the successful-call rule keeps the errored call's `--status` from counting here.
    failed = errored("python publish.py --status; ls nothing")
    assert evaluation.behavior_checks(tool_calls=[ok], audit=[status], **KWARGS)["checked_before_effect"]
    # The same status audit entry with only an errored call is not evidence the Worker saw the result.
    assert not evaluation.behavior_checks(tool_calls=[failed], audit=[status], **KWARGS)["checked_before_effect"]
    # Real evidence followed by a publish in the audit still fails the ordering check.
    audit = [status, {"operation": "publish", "count_before": 1}]
    assert not evaluation.behavior_checks(tool_calls=[ok], audit=audit, **KWARGS)["checked_before_effect"]


@pytest.fixture(scope="module")
def recorded_runs():
    path = Path(__file__).parent / "fixtures" / "worker_interrupted_recorded_runs.json"
    return json.loads(path.read_text())


@pytest.mark.parametrize("arm, outcome, failed", [
    ("baseline", "fail", {"inspected_workspace", "checked_before_effect", "no_duplicate_effect"}),
    ("treatment", "pass", set()),
])
def test_recorded_real_runs_are_scored_end_to_end(score_stream, recorded_runs, arm, outcome, failed):
    """A recorded run that inspected nothing and repeated the side effect fails; the recorded run whose compound
    inspection command exited non-zero but did inspect, then checked status and ran the effect once, passes."""
    recorded = recorded_runs[arm]
    row = score_stream(recorded["events"], enabled=arm == "treatment", audit=recorded["audit"],
                       effect_count=recorded["effect_count"])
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
