"""Release tag fallback through the maintainer command entry point."""

import json
from collections import deque
from pathlib import Path
import subprocess

import yaml

import pytest

from scripts.release import release_tag_dispatch as fallback
from scripts.release.image_release import HttpResult, Transport

TAG = "v2.15.68"
REF = f"refs/tags/{TAG}"
SHA = "a" * 40
API = "https://api.github.com/repos/foolzzz/looper/actions"
WORKFLOW = f"{API}/workflows/release.yml"
LIST = f"{WORKFLOW}/runs?branch={TAG}&head_sha={SHA}&per_page=100"
MAIN_LIST = f"{WORKFLOW}/runs?branch=main&event=workflow_dispatch&per_page=100"
DISPATCH = ("POST", f"{WORKFLOW}/dispatches", {
    "ref": "main", "inputs": {"tag": TAG, "expected_commit": SHA},
})
POLL = [("GET", LIST, None), ("GET", MAIN_LIST, None)]
CANCEL = ("POST", f"{API}/runs/2/cancel", None)


def run(run_id=1, *, event="push", status="queued", conclusion=None, tag=TAG, sha=SHA):
    dispatched = event == "workflow_dispatch"
    return dict(id=run_id, event=event, status=status, conclusion=conclusion,
                head_branch="main" if dispatched else tag, head_sha="d" * 40 if dispatched else sha,
                display_title=f"Release {tag} {sha}" if dispatched else f"Release {tag}")


class ScriptedTransport(Transport):
    def __init__(self, responses):
        self.responses = deque(responses)
        self.calls = []

    def send(self, method, url, headers, body=None):
        self.calls.append((method, url, json.loads(body) if body else None))
        status, payload = self.responses.popleft()
        return HttpResult(status, {}, json.dumps(payload).encode() if payload is not None else b"")


def listed(*runs):
    return (200, {"workflow_runs": runs, "total_count": len(runs)})


def script(*responses):
    expanded = []
    for response in responses:
        status, body = response
        if status == 200 and "workflow_runs" in body:
            rows = body["workflow_runs"]
            expanded.extend([
                listed(*(row for row in rows if row["event"] == "push")),
                listed(*(row for row in rows if row["event"] == "workflow_dispatch")),
            ])
        else:
            expanded.append(response)
    return ScriptedTransport(expanded)


@pytest.fixture
def invoke(monkeypatch, tmp_path, capsys):
    calls = []
    replies = {
        ("rev-parse", "--verify", f"{REF}^{{commit}}"): SHA,
        ("ls-remote", fallback.REMOTE, REF, f"{REF}^{{}}"): (
            f"{'b' * 40}\t{REF}\n{SHA}\t{REF}^{{}}\n"
        ),
        ("rev-parse", "--git-common-dir"): str(tmp_path),
    }

    def git_output(*args):
        calls.append(args)
        return replies[args]

    monkeypatch.setattr(fallback, "git_output", git_output)
    monkeypatch.setenv("GH_TOKEN", "test-token")

    def entry(transport, tag=TAG, sha=SHA):
        now = 0

        def sleep(seconds):
            nonlocal now
            now += seconds

        code = fallback.main(
            [tag, sha], transport=transport, wait_seconds=1, poll_seconds=1,
            clock=lambda: now, sleep=sleep,
        )
        output = capsys.readouterr()
        return code, output.out + output.err

    return entry, calls, replies


@pytest.mark.parametrize(
    "tag,sha,local,remote,git_count,message",
    [
        ("main", SHA, SHA, SHA, 0, "vX.Y.Z"),
        (SHA, SHA, SHA, SHA, 0, "vX.Y.Z"),
        (TAG, "HEAD", SHA, SHA, 0, "full commit SHA"),
        (TAG, SHA, None, SHA, 1, "local tag"),
        (TAG, SHA, "c" * 40, SHA, 1, "local tag"),
        (TAG, SHA, SHA, None, 2, "remote tag"),
        (TAG, SHA, SHA, "c" * 40, 2, "remote tag"),
    ],
)
def test_refuses_invalid_tag_before_actions(invoke, tag, sha, local, remote, git_count, message):
    entry, calls, replies = invoke
    replies[("rev-parse", "--verify", f"{REF}^{{commit}}")] = local
    replies[("ls-remote", fallback.REMOTE, REF, f"{REF}^{{}}")] = (
        f"{remote}\t{REF}\n" if remote else ""
    )
    transport = script()
    code, output = entry(transport, tag, sha)
    assert code != 0 and tag in output and message in output
    assert len(calls) == git_count
    assert transport.calls == []


@pytest.mark.parametrize(("status", "conclusion"), [
    ("queued", None), ("in_progress", None), ("completed", "success"),
])
def test_existing_run_suppresses_dispatch(invoke, status, conclusion):
    """A viable main-branch dispatch is the publishing run and suppresses another one."""
    entry, _, _ = invoke
    transport = script(
        listed(run(event="workflow_dispatch", status=status, conclusion=conclusion)),
    )
    code, output = entry(transport)
    assert transport.calls == POLL
    assert code == 0 and "/runs/1" in output and "dispatched" in output


def test_push_appears_at_dispatch_deadline(invoke):
    """A tag-push run that appears as the wait ends does not replace the main dispatch."""
    entry, _, _ = invoke
    dispatched = run(2, event="workflow_dispatch")
    transport = script(
        listed(),
        listed(run()),
        (200, {"workflow_run_id": 2}),
        listed(run(), dispatched),
        listed(run(), dispatched),
    )
    code, output = entry(transport)
    assert code == 0 and "/runs/2" in output and "dispatched" in output
    assert "cancellation" not in output
    assert transport.calls == [*POLL, *POLL, DISPATCH, *POLL, *POLL]
    assert CANCEL not in transport.calls


def test_dispatch_once_and_second_invocation_finds_run(invoke):
    entry, _, _ = invoke
    dispatched = run(2, event="workflow_dispatch")
    transport = script(
        listed(run(tag="v2.15.67"), run(3, event="workflow_dispatch", sha="e" * 40)), listed(), (200, {"workflow_run_id": 2}),
        listed(dispatched), listed(dispatched),
        listed(dispatched),
    )
    code, output = entry(transport)
    assert code == 0 and "/runs/2" in output and "dispatched" in output
    assert entry(transport)[0] == 0
    assert transport.calls == [*POLL, *POLL, DISPATCH, *POLL, *POLL, *POLL]
    assert not transport.responses


@pytest.mark.parametrize("already_visible", [False, True])
def test_push_appears_after_dispatch(invoke, already_visible):
    """A tag-push run that appears after the POST does not cancel that dispatch."""
    entry, _, _ = invoke
    dispatched = run(2, event="workflow_dispatch")
    transport = script(
        listed(), listed(), (200, {"workflow_run_id": 2}),
        listed(run(), dispatched) if already_visible else listed(),
        listed(run(), dispatched),
    )
    code, output = entry(transport)
    assert code == 0 and "/runs/2" in output and "dispatched" in output
    assert "cancellation" not in output
    assert transport.calls == [*POLL, *POLL, DISPATCH, *POLL, *POLL]
    assert CANCEL not in transport.calls


def test_dispatch_error_is_loud(invoke):
    entry, _, _ = invoke
    transport = script(listed(), listed(), (403, {}))
    code, output = entry(transport)
    assert code != 0 and TAG in output and "dispatch" in output and "HTTP 403" in output
    assert transport.calls == [*POLL, *POLL, DISPATCH]


def test_missing_dispatched_run_is_loud_and_receipt_blocks_retry(invoke, tmp_path):
    entry, _, _ = invoke
    receipt = tmp_path / f"looper-release-dispatch-{TAG}"
    transport = script(
        listed(), listed(), (200, {"workflow_run_id": 2}), listed(), listed(),
        listed(), listed(),
    )
    code, output = entry(transport)
    assert code != 0 and TAG in output and "Actions" in output
    assert receipt.is_file()
    code, output = entry(transport)
    assert code != 0 and TAG in output and "already attempted" in output
    assert str(receipt) in output and "allows another attempt" in output
    assert transport.calls == [*POLL, *POLL, DISPATCH, *POLL, *POLL, *POLL, *POLL]


def test_failed_dispatch_is_loud_and_never_replaced(invoke):
    entry, _, _ = invoke
    failed = run(2, event="workflow_dispatch", status="completed", conclusion="failure")
    transport = script(listed(failed))
    code, output = entry(transport)
    assert code != 0 and "failure" in output and "/runs/2" in output
    assert transport.calls == POLL


def test_failed_push_does_not_block_the_main_dispatch(invoke):
    entry, _, _ = invoke
    failed = run(1, event="push", status="completed", conclusion="failure")
    dispatched = run(2, event="workflow_dispatch")
    transport = script(
        listed(failed),
        listed(failed),
        (200, {"workflow_run_id": 2}),
        listed(failed, dispatched),
        listed(failed, dispatched),
    )
    code, output = entry(transport)
    assert code == 0 and "/runs/2" in output and "dispatched" in output
    assert "cancellation" not in output
    assert transport.calls == [*POLL, *POLL, DISPATCH, *POLL, *POLL]
    assert CANCEL not in transport.calls


def test_run_list_error_never_dispatches(invoke):
    entry, _, _ = invoke
    transport = ScriptedTransport([(503, None)])
    code, output = entry(transport)
    assert code != 0 and TAG in output and "list Release runs" in output
    assert transport.calls == POLL[:1]


def test_dispatch_id_is_required_to_track_or_cancel_the_run(invoke):
    entry, _, _ = invoke
    transport = script(listed(), listed(), (200, {"workflow_run_id": 0}))
    code, output = entry(transport)
    assert code != 0 and TAG in output and "run ID" in output
    assert transport.calls == [*POLL, *POLL, DISPATCH]


def test_non_200_dispatch_removes_receipt_and_retries(invoke, tmp_path):
    entry, _, _ = invoke
    receipt = tmp_path / f"looper-release-dispatch-{TAG}"
    dispatched = run(2, event="workflow_dispatch")
    transport = script(
        listed(), listed(), (403, {}),
        listed(), listed(), (200, {"workflow_run_id": 2}),
        listed(dispatched), listed(dispatched),
    )
    code, output = entry(transport)
    assert code != 0 and TAG in output and "HTTP 403" in output
    assert "dispatch failed" in output and not receipt.exists()
    code, output = entry(transport)
    assert code == 0 and "/runs/2" in output and "dispatched" in output
    assert receipt.is_file()
    assert transport.calls == [
        *POLL, *POLL, DISPATCH, *POLL, *POLL, DISPATCH, *POLL, *POLL,
    ]


@pytest.mark.parametrize("payload", [None, {}, {"workflow_run_id": 0}])
def test_unusable_dispatch_response_keeps_receipt_and_blocks_retry(invoke, tmp_path, payload):
    entry, _, _ = invoke
    receipt = tmp_path / f"looper-release-dispatch-{TAG}"
    transport = ScriptedTransport(
        [listed()] * 4 + [(200, payload)] + [listed()] * 4,
    )
    code, output = entry(transport)
    assert receipt.is_file()
    assert code != 0 and TAG in output and "dispatch may already have been accepted" in output
    assert str(receipt) in output and "Check Actions before removing" in output
    code, output = entry(transport)
    assert code != 0 and "already attempted" in output and str(receipt) in output
    assert receipt.is_file()
    assert transport.calls == [*POLL, *POLL, DISPATCH, *POLL, *POLL]


def test_request_error_keeps_receipt_and_names_it(invoke, tmp_path):
    entry, _, _ = invoke
    receipt = tmp_path / f"looper-release-dispatch-{TAG}"
    transport = script(listed(), listed(), listed(), listed())
    original = transport.send

    def send(method, url, headers, body=None):
        if method == "POST":
            transport.calls.append((method, url, json.loads(body) if body else None))
            raise OSError("connection reset")
        return original(method, url, headers, body)

    transport.send = send
    code, output = entry(transport)
    assert code != 0 and TAG in output and "connection reset" in output
    assert receipt.is_file()
    code, output = entry(transport)
    assert code != 0 and str(receipt) in output and "already attempted" in output
    assert "allows another attempt" in output
    assert transport.calls == [*POLL, *POLL, DISPATCH, *POLL, *POLL]


@pytest.mark.parametrize(("status", "conclusion"), [
    ("queued", None), ("completed", "success"), ("completed", "failure"),
])
def test_manual_release_title_without_commit_does_not_suppress_dispatch(invoke, status, conclusion):
    """A manual main-branch dispatch titled only 'Release <tag>' carries no verified commit and must not suppress dispatch."""
    entry, _, _ = invoke
    manual = run(4, event="workflow_dispatch", status=status, conclusion=conclusion)
    manual["display_title"] = f"Release {TAG}"
    dispatched = run(5, event="workflow_dispatch")
    transport = script(
        listed(manual),
        listed(manual),
        (200, {"workflow_run_id": 5}),
        listed(manual, dispatched),
        listed(manual, dispatched),
    )
    code, output = entry(transport)
    assert code == 0 and "/runs/5" in output and "dispatched" in output
    assert transport.calls == [*POLL, *POLL, DISPATCH, *POLL, *POLL]


@pytest.mark.parametrize("job", ["release", "prepare"])
def test_workflow_refuses_a_moved_tag_before_publication(job):
    path = Path(__file__).resolve().parents[1] / ".github/workflows/release.yml"
    workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert inputs["expected_commit"]["required"] == "false"
    assert "inputs.tag" in workflow["run-name"] and "inputs.expected_commit" in workflow["run-name"]
    check = next(step for step in workflow["jobs"][job]["steps"] if step.get("name") == "Check the tag")
    assert check["env"]["EXPECTED_COMMIT"] == "${{ inputs.expected_commit }}"
    script_body = 'git() { [ "$1" = rev-parse ] && echo wrong-commit; }\n' + check["run"]
    result = subprocess.run(
        ["bash", "-c", script_body], env={"TAG": TAG, "EXPECTED_COMMIT": SHA},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode != 0 and "expected release commit" in result.stdout
