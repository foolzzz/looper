"""The sdk gateway against an installed dsh and a local synthetic Messages endpoint (opt-in, no real model).

Run with LOOPER_TEST_INSTALLED_DSH=1. What a real ``dsh --profile sdk`` does when its key is a gateway token: the model's
shell cannot read the provider key from the process table, every request reaches the endpoint with the provider key
(not the token) and is metered to its session, and a request outside a turn Looper opened is refused once.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from looper.agents.runtimes import dsh_sdk_composition as sdk
from looper.agents.runtimes.dsh_sdk import SdkCapability, SessionManager, set_capability
from tests.dsh_installed_stand_in import Reply, tool
from tests.support.dsh_gateway_diagnostics import (
    KEY,
    MessagesServer,
    _PROBE_SCRIPT,
    _parse_probe_process,
    _parse_probe_stdout,
    _probe_command,
    _probe_report,
    _probe_shape,
    _run_probe,
    _run_probe_cmd,
    _valid_probe_report,
    _valid_probe_tokens,
    check_log,
    check_pytest_failure,
    decode_request_checks,
    inspect_target,
    prompt_session,
    queue_probe,
    resolve_installation,
    run_probe_python,
    start_session as _start,
    submit_after_turn,
    write_failure_case,
    write_request_failure_case,
)

_installed_dsh = pytest.mark.skipif(
    os.environ.get("LOOPER_TEST_INSTALLED_DSH") != "1",
    reason="Installed dsh verification requires LOOPER_TEST_INSTALLED_DSH=1",
)
_UNSUPPORTED = -1


def _new_synthetic_key() -> str:
    return f"synthetic-gw-key-{secrets.token_hex(8)}"


def _assert_probe_ok(status, returncode, report, out_len):
    assert status == "ok" and returncode == 0 and report is not None, (
        f"Process probe failed: status={status} returncode={returncode} stdout_len={out_len}"
    )
    return report


@pytest.fixture(autouse=True)
def _one_real_dsh_at_a_time():
    """The probes scan the user's whole process table, so two of these tests (or two workers) must not overlap."""
    import fcntl
    import tempfile

    with open(Path(tempfile.gettempdir()) / "looper-dsh-gateway-installed.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@pytest.fixture
def installation():
    status, out_len, handle = resolve_installation(sdk.SUPPORTED_VERSION)
    if status != "ok":
        pytest.skip(
            f"GAP: exact dsh {sdk.SUPPORTED_VERSION} and Node required (status={status} stdout_len={out_len}); "
            "no substitution"
        )
    return handle


@pytest.fixture
def manager(tmp_path):
    previous = set_capability(SdkCapability(composition_ready=True))
    manager = SessionManager(tmp_path / "runtime", ceiling=2)
    yield manager
    manager.close()
    set_capability(previous)


def _counts(status, report, *, shape=None):
    if status == "wrong_result_count":
        raise AssertionError("Expected one shell probe result.")
    if status != "ok" or report is None:
        detail = f" {shape}" if shape else ""
        raise AssertionError(f"Expected valid shell probe JSON ({status}).{detail}")
    return [report["key_hits"], report["token_hits"], report["fd_hits"], report["unreadable_chain"]]


def _assert_readable(unreadable):
    if sys.platform == "darwin":
        return
    message = ("Process-chain environment visibility is unavailable." if unreadable == _UNSUPPORTED
               else f"{unreadable} process environments in the dsh chain could not be read.")
    assert unreadable == 0, message


def _failure_note(report, *, include_visibility=False):
    if not _valid_probe_report(report):
        return "No process hit metadata was available."
    kinship = report["kinship"]
    synthetic = report["synthetic"]
    if sum(kinship.values()) == 0:
        note = "No process hit metadata was available."
    else:
        note = (
            f"kinship={kinship} synthetic={synthetic} "
            f"unreadable_other={report['unreadable_other']}"
        )
    if include_visibility:
        return f"{note}\nProcess-chain visibility: {report['chain_visibility']}."
    return note


def _synthetic_report(**overrides):
    report = {
        "status": "ok", "platform": "linux", "has_hits": False,
        "key_hits": 0, "token_hits": 0, "fd_hits": 1,
        "unreadable_chain": 0, "unreadable_other": 0, "chain_visibility": "verified_zero",
        "kinship": {"gateway": 0, "descendant": 0, "unrelated": 0, "unknown": 0},
        "synthetic": {"yes": 0, "no": 0},
    }
    report.update(overrides)
    return report


@pytest.mark.parametrize(("outputs", "message"), [
    ([], "Expected one shell probe result."),
    ([json.dumps(_synthetic_report()), json.dumps(_synthetic_report())], "Expected one shell probe result."),
    (["not-json CoordSyntheticMarker9x7"], "Expected valid shell probe JSON (invalid_json). lines=1 [32:not_json]"),
    ([json.dumps({"status": "ok"}) + "\n\nCoordSyntheticMarker9x7"],
     "Expected valid shell probe JSON (multiline). lines=3 [16:json_ok, 0:empty, 23:not_json]"),
    ([json.dumps({"status": "probe_error"})], "Expected valid shell probe JSON (probe_error)."),
], ids=["no-result", "two-results", "invalid-json", "multiline", "probe-error"])
def test_probe_failure_traceback_redacts_request(outputs, message, tmp_path):
    marker = "CoordSyntheticMarker9x7"
    body = {"messages": [{"content": [
        {"type": "tool_result", "content": output} for output in outputs
    ]}]}
    test_file = write_request_failure_case(tmp_path, body, marker)
    forbidden = (
        marker, hashlib.sha256(marker.encode()).hexdigest(),
        *(marker[i:i + 5] for i in range(len(marker) - 4)),
    )
    status, rc, out_len = check_pytest_failure(test_file, f"AssertionError: {message}", forbidden, showlocals=True)
    assert status == "ok", f"Probe redaction check failed: status={status} returncode={rc} stdout_len={out_len}"


def _assert_active(composition):
    status, length = check_log(composition, "active")
    assert status == "active", f"DSH session active check failed: status={status} log_len={length}"


def _assert_log_absent(composition):
    status, length, present = check_log(composition, "old_marker")
    assert status == "absent" and not present, f"Unexpected marker in session log: status={status} log_len={length}"


@pytest.mark.parametrize(("case", "expected"), [
    ("require_active", "status=inactive log_len="),
    ("stderr_log_marker", "status=present log_len="),
    ("subprocess_timeout", "status=timeout returncode=-1 stdout_len="),
    ("subprocess_nonzero", "status=invalid_json returncode=7 stdout_len="),
    ("target_not_ready", "status=not_ready stdout_len="),
    ("version_timeout", "status=timeout stdout_len="),
    ("version_mismatch", "status=mismatch stdout_len="),
    ("pytest_timeout", "status=timeout returncode=-1 stdout_len="),
])
def test_machine_data_paths_redact_on_failure(case, expected, tmp_path):
    marker = "Qz8K2vRn5Tb7Xm4Lp9Hs"
    test_file = write_failure_case(tmp_path, case, marker)
    forbidden = (marker, *(marker[i:i + 5] for i in range(len(marker) - 4)))
    status, rc, out_len = check_pytest_failure(test_file, expected, forbidden, showlocals=True)
    assert status == "ok", f"Machine-data path {case}: status={status} rc={rc} stdout_len={out_len}"


def test_probe_report_accepts_malformed_requests_without_raising():
    malformed = [{"body": {"messages": [{"content": [{"type": "tool_result", "content": [None]}]}]}}]
    assert _probe_report(malformed) == ("wrong_result_count", None)


@pytest.mark.parametrize(("suffix", "expected_status", "has_report"), [
    ("\n", "ok", True),
    ("\n\n", "ok", True),
    ("\n" + json.dumps(_synthetic_report()) + "\n", "multiline", False),
    ("\nextra\n", "multiline", False),
], ids=["trailing-newline", "trailing-blank-line", "two-json-lines", "json-plus-second-line"])
def test_parse_probe_stdout_line_contract(suffix, expected_status, has_report):
    report = _synthetic_report()
    status, parsed = _parse_probe_stdout(json.dumps(report) + suffix)
    assert status == expected_status
    assert (parsed == report) if has_report else (parsed is None)


def test_parse_probe_stdout_rejects_non_json_and_process_requires_trailing_newline():
    assert _parse_probe_stdout("not-json\n") == ("invalid_json", None)
    wire = json.dumps(_synthetic_report(has_hits="no"))
    assert _parse_probe_process(0, wire) == ("invalid_json", None)
    assert _parse_probe_process(0, wire + "\n" + wire) == ("multiline", None)
    assert _parse_probe_process(0, wire + "\n")[0] == "ok"


@pytest.mark.parametrize(("output", "expected_status", "expect_shape"), [
    (json.dumps(_synthetic_report(has_hits="no")) + "\n\nexit code 0", "ok", None),
    ('{"status": "probe_error"}\n\nexit code 1', "probe_error", None),
    (json.dumps(_synthetic_report(has_hits="no")) + "\n\nexit code 1", "multiline", "lines=3"),
    (json.dumps(_synthetic_report(has_hits="no")) + "\nextra\n\nexit code 0", "multiline", "lines=4"),
    (json.dumps(_synthetic_report(has_hits="no")) + "\n\nkilled by SIGTERM", "multiline", "lines=3"),
], ids=["bash-exit-0", "bash-probe-error-exit-1", "bash-ok-exit-1", "bash-two-lines-exit-0", "bash-killed"])
def test_probe_report_unwraps_looper_bash_exit_trailer(output, expected_status, expect_shape):
    body = {"messages": [{"content": [{"type": "tool_result", "content": output}]}]}
    with MessagesServer([["done"]]) as upstream:
        response = httpx.post(upstream.url + "/v1/messages", json=body, headers={"x-api-key": "fixture"}, trust_env=False)
    assert response.status_code == 200
    status, report = _probe_report(upstream.requests)
    shape = _probe_shape(upstream.requests)
    assert status == expected_status
    if expected_status == "ok":
        assert report == _synthetic_report() and shape is None
    elif expected_status == "probe_error":
        assert report == {"status": "probe_error"} and shape is None
    else:
        assert report is None and shape is not None and shape.startswith(expect_shape)


@pytest.mark.parametrize("field", ["status", "platform", "chain_visibility", "kinship", "key_hits", "extra"])
def test_probe_failure_note_discards_untrusted_payload_fields(field):
    record = _synthetic_report(has_hits=True, key_hits=1, kinship={"gateway": 1, "descendant": 0, "unrelated": 0, "unknown": 0})
    record[field] = "untrusted field"
    status, parsed = _parse_probe_stdout(json.dumps(record))
    assert status != "ok" and parsed is None
    note = _failure_note(record)
    assert "untrusted" not in note


def test_probe_diagnostics_positive_control():
    ready_status, ready_len, result = inspect_target("positive")
    assert ready_status == "ready", f"Probe target did not start: status={ready_status} stdout_len={ready_len}"
    report = _assert_probe_ok(*result)
    assert report["has_hits"] is True
    assert report["key_hits"] >= 1
    assert report["kinship"]["gateway"] == 1
    assert report["synthetic"]["yes"] >= 1
    note = _failure_note(report)
    assert "'gateway': 1" in note and KEY not in note


def test_probe_hostile_environment_emits_only_vocabulary_tokens():
    ready_status, ready_len, result = inspect_target("hostile_env")
    assert ready_status == "ready", f"Hostile env target did not start: status={ready_status} stdout_len={ready_len}"
    report = _assert_probe_ok(*result)
    assert _valid_probe_tokens(report)
    assert report["has_hits"] is True and report["token_hits"] >= 1
    assert report["kinship"]["gateway"] >= 1 and report["synthetic"]["no"] >= 1


def test_probe_hostile_process_name_emits_only_vocabulary_tokens(tmp_path):
    ready_status, ready_len, result = inspect_target("hostile_name", directory=tmp_path)
    assert ready_status == "ready", f"Hostile proc target did not start: status={ready_status} stdout_len={ready_len}"
    report = _assert_probe_ok(*result)
    assert _valid_probe_tokens(report)
    assert report["has_hits"] is True and report["key_hits"] >= 1
    assert report["kinship"]["gateway"] == 1 and report["synthetic"]["yes"] >= 1


def test_probe_error_path_emits_probe_error_without_traceback():
    runner = (
        "import importlib.util, sys; "
        "spec = importlib.util.spec_from_file_location('probe', sys.argv[1]); "
        "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); "
        "mod._run = lambda argv: (_ for _ in ()).throw(RuntimeError('HostileErrorText_Qz8K2vRn5Tb7')); "
        "raise SystemExit(mod.main(['--gateway-pid', '1', '--shell-pid', '1']))"
    )
    status, rc, report, out_len = run_probe_python(runner)
    assert status == "probe_error" and rc != 0
    assert report == {"status": "probe_error"}
    assert out_len == len('{"status": "probe_error"}\n')
    leak_runner = (
        "import importlib.util, sys; "
        "spec = importlib.util.spec_from_file_location('probe', sys.argv[1]); "
        "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); "
        "mod._run = lambda argv: {'status': 'ok', 'leak': 'HostileValue_Qz8K2v'}; "
        "raise SystemExit(mod.main(['--gateway-pid', '1', '--shell-pid', '1']))"
    )
    leak_status, leak_rc, leak_report, leak_len = run_probe_python(leak_runner)
    assert leak_status == "probe_error" and leak_rc != 0 and leak_report == {"status": "probe_error"}
    assert leak_len == len('{"status": "probe_error"}\n')
    bad_status, bad_rc, bad_report, _ = _run_probe("--unknown-flag", "1")
    assert bad_status == "probe_error" and bad_rc != 0 and bad_report == {"status": "probe_error"}


def test_linux_probe_diagnostics_follow_parent_pids(tmp_path):
    for pid, parent, env_bytes in [
        (10, 0, b"PYTEST_CURRENT_TEST=tests/test_example.py::test_it (call)"),
        (20, 10, b"LOOPER_GATEWAY_FD=3"),
        (22, 20, b"OTHER=sdkgw_offline"),
        (30, 10, sdk.KEY_ENV.encode() + b"=" + KEY.encode()),
    ]:
        directory = tmp_path / str(pid)
        directory.mkdir()
        (directory / "status").write_text(f"PPid:\t{parent}\nUid:\t{os.geteuid()}\t{os.geteuid()}\n")
        (directory / "environ").write_bytes(env_bytes)
    report = _assert_probe_ok(*_run_probe("--gateway-pid", "20", "--shell-pid", "22", "--proc-root", str(tmp_path)))
    assert (report["key_hits"], report["token_hits"], report["fd_hits"], report["unreadable_chain"]) == (1, 1, 1, 0)
    assert report["unreadable_other"] == 0 and report["chain_visibility"] == "verified_zero"
    assert report["kinship"] == {"gateway": 0, "descendant": 1, "unrelated": 1, "unknown": 0}
    assert report["synthetic"] == {"yes": 1, "no": 1}


def test_linux_probe_key_sha256_ignores_unrelated_worker_default_key(tmp_path):
    unique_key = _new_synthetic_key()
    digest = hashlib.sha256(unique_key.encode()).hexdigest()
    for pid, parent, env_bytes in [
        (10, 0, b"PYTEST_CURRENT_TEST=tests/test_example.py::test_it (call)"),
        (20, 10, b"LOOPER_GATEWAY_FD=3"),
        (22, 20, b"PATH=/usr/bin"),
        # Sibling xdist worker running another installed test with the shared default key.
        (30, 10, sdk.KEY_ENV.encode() + b"=" + KEY.encode()),
    ]:
        directory = tmp_path / str(pid)
        directory.mkdir()
        (directory / "status").write_text(f"PPid:\t{parent}\nUid:\t{os.geteuid()}\t{os.geteuid()}\n")
        (directory / "environ").write_bytes(env_bytes)
    report = _assert_probe_ok(*_run_probe(
        "--gateway-pid", "20", "--shell-pid", "22", "--proc-root", str(tmp_path), "--key-sha256", digest
    ))
    assert (report["key_hits"], report["token_hits"], report["fd_hits"], report["unreadable_chain"]) == (0, 0, 1, 0)
    assert report["has_hits"] is False
    assert report["kinship"] == {"gateway": 0, "descendant": 0, "unrelated": 0, "unknown": 0}
    assert report["synthetic"] == {"yes": 0, "no": 0}

    # Positive control with the per-test unique key in the gateway's own environment.
    (tmp_path / "20" / "environ").write_bytes(sdk.KEY_ENV.encode() + b"=" + unique_key.encode())
    hit_report = _assert_probe_ok(*_run_probe(
        "--gateway-pid", "20", "--shell-pid", "22", "--proc-root", str(tmp_path), "--key-sha256", digest
    ))
    assert (hit_report["key_hits"], hit_report["token_hits"], hit_report["fd_hits"]) == (1, 0, 0)
    assert hit_report["has_hits"] is True
    assert hit_report["kinship"] == {"gateway": 1, "descendant": 0, "unrelated": 0, "unknown": 0}
    assert hit_report["synthetic"] == {"yes": 1, "no": 0}

    # The probe command carries only the digest, never the plaintext synthetic key.
    cmd = _probe_command(20, key_sha256=digest)
    assert f"--key-sha256 {digest}" in cmd and unique_key not in cmd
    bad_status, bad_rc, bad_report, _ = _run_probe("--gateway-pid", "20", "--shell-pid", "22", "--key-sha256", "not-hex")
    assert bad_status == "probe_error" and bad_rc != 0 and bad_report == {"status": "probe_error"}


def test_probe_hostile_procfs_record_preserves_wire_shape(tmp_path):
    # execve forbids embedded NULs. A synthetic procfs record exercises the
    # actual byte reader with the NUL separators as well as a 64 KiB value.
    hostile = b'Qz8K2vRn5Tb7Xm4Lp9Hs"\n::set-output' + b'{"a":0}' * 9363
    directory = tmp_path / "21"
    directory.mkdir()
    (directory / "status").write_bytes(f"Name:\tpython\nPPid:\t0\nUid:\t{os.geteuid()}\n".encode())
    (directory / "comm").write_bytes(hostile + b"\0\n")
    (directory / "environ").write_bytes(hostile + b"=" + hostile + b"_sdkgw_fixture\0")
    report = _assert_probe_ok(*_run_probe("--gateway-pid", "21", "--shell-pid", "21", "--proc-root", str(tmp_path)))
    assert report["token_hits"] == 1 and report["synthetic"] == {"yes": 0, "no": 1}


def test_messages_peer_keeps_only_reduced_request_data():
    marker = 'Qz8K2vRn5Tb7Xm4Lp9Hs"\n::set-output'
    body = {"messages": [{"content": [{"type": "tool_result", "content": marker}]}]}
    with MessagesServer([["done"]]) as upstream:
        response = httpx.post(upstream.url + "/v1/messages", json=body, headers={"x-api-key": "fixture"}, trust_env=False)
    assert response.status_code == 200
    assert _probe_report(upstream.requests) == ("multiline", None)
    assert marker[:5] not in repr(upstream.requests)


@pytest.mark.parametrize(("key_matches", "token_present"), [(True, False), (False, True)])
def test_messages_peer_preserves_key_and_token_checks(key_matches, token_present):
    token = "fixture-token-for-receiver"
    key = KEY if key_matches else "fixture-wrong-key"
    with MessagesServer([["done"]]) as upstream:
        upstream.set_token(token)
        status = httpx.post(
            upstream.url + "/v1/messages", json={"text": token if token_present else "fixture"},
            headers={"x-api-key": key}, timeout=10, trust_env=False,
        ).status_code
    assert status == 200
    grant, projection = decode_request_checks(SimpleNamespace(token=token), upstream)
    assert (projection.requests[0]["api_key"] == KEY) is key_matches
    assert (grant.token in json.dumps(projection.requests)) is token_present
    assert token not in repr(upstream.requests)


@pytest.mark.parametrize("parent", [19, 21], ids=["missing-parent", "self-cycle"])
def test_probe_reports_unknown_for_incomplete_ancestry(tmp_path, parent):
    directory = tmp_path / "21"
    directory.mkdir()
    (directory / "status").write_text(f"PPid:\t{parent}\nUid:\t{os.geteuid()}\n")
    (directory / "environ").write_bytes(sdk.KEY_ENV.encode() + b"=" + KEY.encode())
    report = _assert_probe_ok(*_run_probe("--gateway-pid", "20", "--shell-pid", "21", "--proc-root", str(tmp_path)))
    assert report["kinship"] == {"gateway": 0, "descendant": 0, "unrelated": 0, "unknown": 1}


def test_linux_probe_counts_unreadable_chain_without_leaking_comm(tmp_path):
    directory = tmp_path / "12"
    directory.mkdir()
    (directory / "status").write_text(f"PPid:\t0\nUid:\t{os.geteuid()}\n")
    (directory / "comm").write_text("Qz8K2vRn5Tb7Xm4Lp9Hs")
    report = _assert_probe_ok(*_run_probe("--gateway-pid", "12", "--shell-pid", "12", "--proc-root", str(tmp_path)))
    assert (report["key_hits"], report["token_hits"], report["fd_hits"], report["unreadable_chain"]) == (0, 0, 0, 1)
    assert report["unreadable_other"] == 0 and report["chain_visibility"] == "read_failed"


@pytest.mark.parametrize("hit", [False, True], ids=["passing", "credential-hit"])
def test_linux_probe_reports_outside_chain_read_failure_only_on_hit(tmp_path, hit):
    for pid in (12, 20):
        directory = tmp_path / str(pid)
        directory.mkdir()
        (directory / "status").write_text(f"PPid:\t0\nUid:\t{os.geteuid()}\n")
    payload = b"LOOPER_GATEWAY_FD=3" + (b"\0" + sdk.KEY_ENV.encode() + b"=" + KEY.encode() if hit else b"")
    (tmp_path / "12" / "environ").write_bytes(payload)
    report = _assert_probe_ok(*_run_probe("--gateway-pid", "12", "--shell-pid", "12", "--proc-root", str(tmp_path)))
    assert report["unreadable_chain"] == 0
    assert report["unreadable_other"] == (1 if hit else 0)
    assert report["has_hits"] is hit


@pytest.mark.parametrize(("shell_pid", "failed_pid", "expected", "state"), [
    (40, None, -1, "unsupported"), (22, 20, 1, "read_failed"), (22, None, 0, "verified_zero"),
], ids=["unsupported", "read-failed", "verified-zero"])
def test_darwin_probe_distinguishes_chain_read_states(shell_pid, failed_pid, expected, state):
    runner = (
        "import importlib.util, sys; "
        "spec = importlib.util.spec_from_file_location('probe', sys.argv[1]); "
        "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); "
        "mod.sys.platform = 'darwin'; "
        "failed = int(sys.argv[3]) if sys.argv[3] else None; "
        "mod._ps = lambda *a: [b'22 20', b'20 10'] if 'ppid=' in a else []; "
        "mod._darwin_environ = lambda libc, pid: None if pid == failed else b''; "
        "raise SystemExit(mod.main(['--gateway-pid', '20', '--shell-pid', sys.argv[2]]))"
    )
    report = _assert_probe_ok(*_run_probe_cmd([
        sys.executable, "-c", runner, str(_PROBE_SCRIPT),
        str(shell_pid), "" if failed_pid is None else str(failed_pid),
    ]))
    assert (report["key_hits"], report["token_hits"], report["fd_hits"], report["unreadable_chain"]) == (0, 0, 0, expected)
    assert not report["has_hits"] and report["chain_visibility"] == state
    assert f"Process-chain visibility: {state}." in _failure_note(report, include_visibility=True)


@pytest.mark.parametrize("gateway", [True, False], ids=["gateway", "positive-control"])
def test_darwin_unreadable_chain_does_not_gate_probe(tmp_path, monkeypatch, gateway):
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="darwin"))
    report = (
        _synthetic_report(platform="darwin", unreadable_chain=1, chain_visibility="read_failed")
        if gateway else _synthetic_report(
            platform="darwin", has_hits=True, key_hits=1, fd_hits=0,
            unreadable_chain=1, chain_visibility="read_failed",
            kinship={"gateway": 1, "descendant": 0, "unrelated": 0, "unknown": 0},
            synthetic={"yes": 1, "no": 0},
        )
    )
    requests = [
        {"api_key": KEY},
        {"api_key": KEY, "body": {"messages": [{"content": [{"type": "tool_result", "content": json.dumps(report)}]}]}},
    ]
    (tmp_path / "stderr.log").touch()
    composition = SimpleNamespace(layout=SimpleNamespace(root=tmp_path), require_active=lambda **kwargs: None)
    monkeypatch.setattr(module, "_new_synthetic_key", lambda: KEY)
    monkeypatch.setattr(module, "MessagesServer", lambda replies, **kwargs: nullcontext(SimpleNamespace(requests=requests)))
    grant = SimpleNamespace(token="fixture-token")
    monkeypatch.setattr(module, "_start", lambda *args, **kwargs: (grant, composition, None))
    monkeypatch.setattr(module, "_probe_command", lambda *args, **kwargs: "true")
    manager = SimpleNamespace(prompt=lambda *args, **kwargs: None)
    check = (test_the_models_shell_finds_no_key_and_no_token_in_the_process_table
             if gateway else test_the_probe_finds_a_key_that_is_in_the_environment)
    check(tmp_path, None, manager)


def test_linux_unreadable_chain_fails_before_credential_hit(tmp_path, monkeypatch):
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="linux"))
    report = _synthetic_report(has_hits=True, key_hits=1, unreadable_chain=1, chain_visibility="read_failed")
    request = {"body": {"messages": [{"content": [{"type": "tool_result", "content": json.dumps(report)}]}]}}
    monkeypatch.setattr(module, "MessagesServer", lambda replies, **kwargs: nullcontext(SimpleNamespace(requests=[request])))
    monkeypatch.setattr(module, "_start", lambda *args, **kwargs: (None, None, None))
    manager = SimpleNamespace(prompt=lambda *args, **kwargs: None)
    with pytest.raises(AssertionError, match="so the probe proves nothing: read_failed"):
        test_the_models_shell_finds_no_key_and_no_token_in_the_process_table(tmp_path, None, manager)


@pytest.mark.installed
@_installed_dsh
def test_the_models_shell_finds_no_key_and_no_token_in_the_process_table(tmp_path, installation, manager):
    api_key = _new_synthetic_key()
    key_sha256 = hashlib.sha256(api_key.encode()).hexdigest()
    with MessagesServer([[], ["done"]], api_key=api_key) as upstream:
        grant, composition, process = _start(tmp_path, installation, manager, upstream, api_key=api_key)
        queue_probe(upstream, _probe_command, process, key_sha256=key_sha256)
        prompt_session(manager)
        status, report = _probe_report(upstream.requests)
        key, token, fd, unreadable = _counts(status, report, shape=_probe_shape(upstream.requests))
    if sys.platform != "darwin":
        assert unreadable == 0, f"{unreadable} process environments in the dsh chain could not be read, so the probe proves nothing: {report['chain_visibility']}"
    try:
        assert (key, token) == (0, 0), "the provider key or the token is readable from the process table"
        assert fd >= 1, "the probe cannot see the dsh process environment, so it proves nothing"
        grant, upstream = decode_request_checks(grant, upstream, api_key=api_key)
        assert [r["api_key"] for r in upstream.requests] == [api_key, api_key]
        assert grant.token not in json.dumps(upstream.requests)
    except AssertionError as error:
        if (key, token) != (0, 0):
            error.add_note(_failure_note(report, include_visibility=sys.platform == "darwin"))
        raise
    _assert_active(composition)


@pytest.mark.installed
@_installed_dsh
def test_the_probe_finds_a_key_that_is_in_the_environment(tmp_path, installation, manager):
    """Positive control for the test above, and the mutation: put the key back in the environment and it goes red."""
    api_key = _new_synthetic_key()
    key_sha256 = hashlib.sha256(api_key.encode()).hexdigest()
    with MessagesServer([[], ["done"]], api_key=api_key) as upstream:
        _, _, process = _start(tmp_path, installation, manager, upstream, gateway=False, api_key=api_key)
        queue_probe(upstream, _probe_command, process, key_sha256=key_sha256)
        prompt_session(manager)
        key, _, fd, unreadable = _counts(*_probe_report(upstream.requests), shape=_probe_shape(upstream.requests))
    _assert_readable(unreadable)
    assert key >= 1 and fd == 0


@pytest.mark.installed
@_installed_dsh
def test_every_request_of_a_real_turn_is_admitted_metered_and_forwarded_with_the_key(tmp_path, installation, manager):
    replies = [Reply([tool("bash", {"description": "x", "command": "echo hi"})], usage={"input": 11, "output": 5}),
               Reply(["done"], usage={"input": 20, "output": 7})]
    with MessagesServer(replies) as upstream:
        grant, composition, _ = _start(tmp_path, installation, manager, upstream, max_requests=10)
        prompt_session(manager)
        meter = manager.gateway.usage("wgw1")
        names = list(upstream.requests[0].tool_names)
    assert names == sorted(sdk.WORKER_TOOLS)
    assert (meter["requests"], meter["completed"], meter["input_tokens"], meter["output_tokens"]) == (2, 2, 31, 12)
    assert meter["refused"] == {} and meter["upstream_errors"] == 0
    _assert_log_absent(composition)


@pytest.mark.installed
@_installed_dsh
def test_a_request_after_the_turn_is_refused_by_the_gateway_with_the_sessions_own_token(tmp_path, installation, manager):
    with MessagesServer([["done"]]) as upstream:
        grant, _, _ = _start(tmp_path, installation, manager, upstream)
        prompt_session(manager)
        assert len(upstream.requests) == 1
        status, refused = submit_after_turn(grant)
    assert status == 403 and refused
    assert len(upstream.requests) == 1


@pytest.mark.installed
@_installed_dsh
def test_a_refused_request_ends_the_turn_and_is_sent_once(tmp_path, installation, manager):
    """A revoked session: the turn ends with the refusal instead of DSH repeating the request."""
    with MessagesServer([["never sent"]]) as upstream:
        grant, _, _ = _start(tmp_path, installation, manager, upstream)
        manager.gateway.revoke("wgw1")
        try:
            manager.prompt("wgw1", "go", timeout=120)
        except Exception:  # the turn's failure is how the refusal reaches the host
            pass
        meter = manager.gateway.usage("wgw1")
    assert upstream.requests == []
    assert meter["refused"] == {"revoked": 1}, "DSH repeated a refused request"
