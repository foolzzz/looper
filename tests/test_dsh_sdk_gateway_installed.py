"""The sdk gateway against an installed dsh and a local synthetic Messages endpoint (opt-in, no real model).

Run with LOOPER_TEST_INSTALLED_DSH=1. What a real ``dsh --profile sdk`` does when its key is a gateway token: the model's
shell cannot read the provider key from the process table, every request reaches the endpoint with the provider key
(not the token) and is metered to its session, and a request outside a turn Looper opened is refused once.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from looper.agents.runtimes import dsh_sdk_composition as sdk
from looper.agents.runtimes.dsh_sdk import SdkCapability, SessionManager, set_capability
from tests.dsh_installed_stand_in import MessagesServer, Reply, tool

_installed_dsh = pytest.mark.skipif(
    os.environ.get("LOOPER_TEST_INSTALLED_DSH") != "1",
    reason="Installed dsh verification requires LOOPER_TEST_INSTALLED_DSH=1",
)
KEY = "synthetic-offline-key"
MODEL = "deepseek-flash"
_UNSUPPORTED = -1
_PROBE_SCRIPT = Path(__file__).resolve().parent / "support" / "dsh_process_probe.py"
_PROBE_VOCABULARY = frozenset({
    "status", "platform", "has_hits", "key_hits", "token_hits", "fd_hits",
    "unreadable_chain", "unreadable_other", "chain_visibility", "kinship", "synthetic",
    "ok", "probe_error", "darwin", "linux", "other", "unsupported", "read_failed", "verified_zero",
    "gateway", "descendant", "unrelated", "unknown", "yes", "no",
})
_REPORT_KEYS = frozenset({
    "status", "platform", "has_hits", "key_hits", "token_hits", "fd_hits",
    "unreadable_chain", "unreadable_other", "chain_visibility", "kinship", "synthetic",
})
_KINSHIP_KEYS = frozenset({"gateway", "descendant", "unrelated", "unknown"})
_SYNTHETIC_KEYS = frozenset({"yes", "no"})


def _valid_probe_tokens(obj):
    if type(obj) in (bool, int):
        return True
    if type(obj) is str:
        return obj in _PROBE_VOCABULARY
    return type(obj) is dict and all(type(k) is str and k in _PROBE_VOCABULARY and _valid_probe_tokens(v) for k, v in obj.items())


def _valid_probe_report(report):
    if type(report) is not dict or set(report) != _REPORT_KEYS:
        return False
    if report["status"] != "ok" or report["platform"] not in ("darwin", "linux", "other"):
        return False
    if type(report["has_hits"]) is not bool:
        return False
    if report["chain_visibility"] not in ("unsupported", "read_failed", "verified_zero"):
        return False
    int_keys = ("key_hits", "token_hits", "fd_hits", "unreadable_chain", "unreadable_other")
    if any(type(report[k]) is not int for k in int_keys):
        return False
    kinship, synthetic = report["kinship"], report["synthetic"]
    if type(kinship) is not dict or set(kinship) != _KINSHIP_KEYS or any(type(v) is not int for v in kinship.values()):
        return False
    return type(synthetic) is dict and set(synthetic) == _SYNTHETIC_KEYS and all(type(v) is int for v in synthetic.values())


def _parse_probe_stdout(text):
    lines = text.splitlines()
    if len(lines) != 1:
        return "multiline", None
    try:
        parsed = json.loads(lines[0])
    except (ValueError, RecursionError):
        return "invalid_json", None
    if type(parsed) is not dict or not _valid_probe_tokens(parsed):
        return "invalid_vocabulary", None
    if parsed == {"status": "probe_error"}:
        return "probe_error", parsed
    if _valid_probe_report(parsed):
        return "ok", parsed
    return "invalid_schema", None


def _run_probe_cmd(cmd, *, timeout=15, shell=False):
    try:
        proc = subprocess.run(
            cmd, shell=shell, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return "timeout", -1, None, len(exc.output) if exc.output is not None else 0
    status, report = _parse_probe_stdout(proc.stdout)
    return status, proc.returncode, report, len(proc.stdout)


def _run_probe(*args, timeout=15):
    return _run_probe_cmd([sys.executable, str(_PROBE_SCRIPT), *args], timeout=timeout)


def _assert_probe_ok(status, returncode, report, out_len):
    assert status == "ok" and returncode == 0 and report is not None, (
        f"Process probe failed: status={status} returncode={returncode} stdout_len={out_len}"
    )
    return report


def _wait_ready(process):
    line = process.stdout.readline()
    return ("ready" if line == b"ready\n" else "not_ready"), len(line)


def _check_dsh_version(executable, expected, *, timeout=15):
    try:
        proc = subprocess.run(
            [executable, "--version"], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return "timeout", len(exc.output) if exc.output is not None else 0
    out_len = len(proc.stdout)
    if proc.returncode != 0:
        return "nonzero", out_len
    if proc.stdout.strip().removeprefix("dsh ") != expected:
        return "mismatch", out_len
    return "ok", out_len


def _check_active(composition):
    path = composition.layout.root / "stderr.log"
    try:
        length = path.stat().st_size
        composition.require_active(stderr=path.read_text(errors="replace"))
    except OSError:
        return "missing", 0
    except sdk.PluginInactive:
        return "inactive", length
    except Exception:
        return "check_error", length
    return "active", length


def _assert_active(composition):
    status, length = _check_active(composition)
    assert status == "active", f"DSH session active check failed: status={status} log_len={length}"


def _check_log_absent(path, marker):
    try:
        length = path.stat().st_size
        present = marker.encode() in path.read_bytes()
    except OSError:
        return "missing", 0
    return ("present" if present else "absent"), length


def _assert_log_absent(path, marker):
    status, length = _check_log_absent(path, marker)
    assert status == "absent", f"Unexpected marker in session log: status={status} log_len={length}"


def _check_pytest_failure_redaction(test_file, message, forbidden, *, timeout=30, showlocals=False):
    repo_root = str(Path(__file__).resolve().parents[1])
    cmd = [sys.executable, "-m", "pytest", "--noconftest", "--rootdir", str(test_file.parent),
           "-o", "addopts=", "--tb=long", "--color=no", *(["--showlocals"] if showlocals else []), str(test_file)]
    try:
        proc = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=timeout, env={**os.environ, "PYTHONPATH": repo_root},
        )
    except subprocess.TimeoutExpired as exc:
        return "timeout", -1, len(exc.output) if exc.output is not None else 0
    out_len = len(proc.stdout)
    if proc.returncode != pytest.ExitCode.TESTS_FAILED:
        return "wrong_exit", proc.returncode, out_len
    if message not in proc.stdout:
        return "missing_message", proc.returncode, out_len
    if any(part in proc.stdout for part in forbidden):
        return "leaked", proc.returncode, out_len
    return "ok", proc.returncode, out_len


def _probe_command(process):
    return (
        shlex.join((sys.executable, str(_PROBE_SCRIPT), "--gateway-pid", str(process.pid), "--shell-pid"))
        + ' "$$" 2>/dev/null'
    )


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
    executable, node = shutil.which("dsh"), shutil.which("node")
    if not executable or not node:
        pytest.skip(f"GAP: installed dsh {sdk.SUPPORTED_VERSION} and Node are required; no replacement/download")
    status, out_len = _check_dsh_version(executable, sdk.SUPPORTED_VERSION)
    if status != "ok":
        pytest.skip(
            f"GAP: exact dsh {sdk.SUPPORTED_VERSION} unavailable (status={status} stdout_len={out_len}); no substitution"
        )
    return executable, node


@pytest.fixture
def manager(tmp_path):
    previous = set_capability(SdkCapability(composition_ready=True))
    manager = SessionManager(tmp_path / "runtime", ceiling=2)
    yield manager
    manager.close()
    set_capability(previous)


def _inherited(installation):
    return {"PATH": os.pathsep.join((str(Path(installation[1]).parent), os.defpath, "/bin", "/usr/bin")),
            "LANG": "en_US.UTF-8", "NO_COLOR": "1"}


def _start(tmp_path, installation, manager, upstream, *, gateway=True, session="wgw1", **register):
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    if gateway:
        grant = manager.gateway.register(session, upstream=upstream.url, api_key=KEY, model=MODEL,
                                         tools=sdk.WORKER_TOOLS, turn_open=lambda: manager.turn_open(session),
                                         **register)
        composition = sdk.compose(root=manager.session_path(session), role="worker", route="deepseek-official",
                                  model=MODEL, base_url=grant.base_url, workspace=workspace, gateway=True,
                                  inherited=_inherited(installation))
        secret = grant.token.encode()
    else:  # the launch this change replaced: the key in the process environment (a positive control)
        grant, secret = None, None
        composition = sdk.compose(root=manager.session_path(session), role="worker", route="deepseek-official",
                                  model=MODEL, base_url=upstream.url, workspace=workspace,
                                  binding={sdk.KEY_ENV: KEY}, inherited=_inherited(installation))
    process = manager.start(session, cwd=workspace, provider="deepseek-official", model=MODEL, role="worker",
                            composition=composition, executable=installation[0], secret=secret)
    return grant, composition, process


def _tool_results(requests):
    # Keep malformed request data out of pytest's traceback arguments.
    try:
        found = []
        for message in requests[-1]["body"]["messages"]:
            for block in message["content"] if isinstance(message["content"], list) else []:
                if block.get("type") == "tool_result":
                    content = block["content"]
                    found.append(content if type(content) is str else "".join(p.get("text", "") for p in content))
        return found
    except (AttributeError, IndexError, KeyError, TypeError):
        return []


def _probe_report(requests):
    results = _tool_results(requests)
    if len(results) != 1:
        return "wrong_result_count", None
    return _parse_probe_stdout(results[0])


def _counts(status, report):
    if status == "wrong_result_count":
        raise AssertionError("Expected one shell probe result.")
    if status != "ok" or report is None:
        raise AssertionError(f"Expected valid shell probe JSON ({status}).")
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
    (["not-json"], "Expected valid shell probe JSON (invalid_json)."),
    ([json.dumps({"status": "probe_error"})], "Expected valid shell probe JSON (probe_error)."),
], ids=["no-result", "two-results", "invalid-json", "probe-error"])
def test_probe_failure_traceback_redacts_request(outputs, message, tmp_path):
    marker = "CoordSyntheticMarker9x7"
    requests = [{"api_key": marker, "body": {"messages": [{"content": [
        {"type": "tool_result", "content": output} for output in outputs
    ]}]}}]
    test_file = tmp_path / "test_probe_failure.py"
    test_file.write_text(
        "from tests.test_dsh_sdk_gateway_installed import _counts, _probe_report\n"
        f"REQUESTS = {requests!r}\n"
        "def test_probe_failure():\n"
        "    requests = REQUESTS\n"
        "    _counts(*_probe_report(requests))\n"
    )
    forbidden = (
        "requests = [", marker, hashlib.sha256(marker.encode()).hexdigest(),
        *(marker[i:i + 5] for i in range(len(marker) - 4)),
    )
    status, rc, out_len = _check_pytest_failure_redaction(test_file, f"AssertionError: {message}", forbidden)
    assert status == "ok", f"Probe redaction check failed: status={status} returncode={rc} stdout_len={out_len}"


@pytest.mark.parametrize("case", ["require_active", "stderr_log_marker", "subprocess_timeout"])
def test_machine_data_paths_redact_on_failure(case, tmp_path):
    secret = "Qz8K2vRn5Tb7Xm4Lp9Hs"
    test_file = tmp_path / f"test_{case}_failure.py"
    if case == "require_active":
        (tmp_path / "stderr.log").write_text(f"did not activate {secret}\n")
        test_file.write_text(
            "from pathlib import Path\n"
            "from looper.agents.runtimes import dsh_sdk_composition as sdk\n"
            "from tests.test_dsh_sdk_gateway_installed import _assert_active\n"
            "def test_fail():\n"
            f"    comp = sdk.SdkComposition(sdk.SdkLayout(Path({str(tmp_path)!r})), [], {{}}, (), '', '')\n"
            "    _assert_active(comp)\n"
        )
        expected = "status=inactive log_len="
    elif case == "stderr_log_marker":
        (tmp_path / "stderr.log").write_text(f"LOOPER_GATEWAY {secret}\n")
        test_file.write_text(
            "from pathlib import Path\n"
            "from tests.test_dsh_sdk_gateway_installed import _assert_log_absent\n"
            "def test_fail():\n"
            f"    _assert_log_absent(Path({str(tmp_path / 'stderr.log')!r}), 'LOOPER_GATEWAY')\n"
        )
        expected = "status=present log_len="
    else:
        slow = tmp_path / "slow.py"
        slow.write_text(
            f"import sys, time\nprint({secret!r}, flush=True)\n"
            f"print({secret!r}, file=sys.stderr, flush=True)\ntime.sleep(5)\n"
        )
        test_file.write_text(
            "import sys\n"
            "from tests.test_dsh_sdk_gateway_installed import _assert_probe_ok, _run_probe_cmd\n"
            "def test_fail():\n"
            f"    _assert_probe_ok(*_run_probe_cmd([sys.executable, {str(slow)!r}], timeout=0.2))\n"
        )
        expected = "status=timeout returncode=-1 stdout_len="
    forbidden = (secret, *(secret[i:i + 5] for i in range(len(secret) - 4)))
    status, rc, out_len = _check_pytest_failure_redaction(test_file, expected, forbidden, showlocals=True)
    assert status == "ok", f"Machine-data path {case} leaked or missed message: status={status} rc={rc} stdout_len={out_len}"


def test_dsh_version_timeout_converts_to_status_and_length(tmp_path):
    secret = "VersionSecretTimeout8k4"
    script = tmp_path / "slow_dsh.py"
    script.write_text(
        f"import sys, time\nprint({secret!r}, flush=True)\nprint({secret!r}, file=sys.stderr, flush=True)\ntime.sleep(5)\n"
    )
    wrapper = tmp_path / "slow_dsh"
    wrapper.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} \"$@\"\n")
    wrapper.chmod(0o700)
    status, out_len = _check_dsh_version(str(wrapper), sdk.SUPPORTED_VERSION, timeout=0.2)
    assert status == "timeout" and out_len >= 0


def test_probe_report_accepts_malformed_requests_without_raising():
    malformed = [{"body": {"messages": [{"content": [{"type": "tool_result", "content": [None]}]}]}}]
    assert _probe_report(malformed) == ("wrong_result_count", None)


@pytest.mark.parametrize("field", ["status", "platform", "chain_visibility", "kinship", "key_hits", "extra"])
def test_probe_failure_note_discards_untrusted_payload_fields(field):
    record = _synthetic_report(has_hits=True, key_hits=1, kinship={"gateway": 1, "descendant": 0, "unrelated": 0, "unknown": 0})
    record[field] = "untrusted field"
    status, parsed = _parse_probe_stdout(json.dumps(record))
    assert status != "ok" and parsed is None
    note = _failure_note(record)
    assert "untrusted" not in note


def test_probe_diagnostics_positive_control():
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; print('ready', flush=True); sys.stdin.read()"],
        env={sdk.KEY_ENV: KEY}, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as process:
        try:
            ready_status, ready_len = _wait_ready(process)
            assert ready_status == "ready", f"Probe target did not start: status={ready_status} len={ready_len}"
            report = _assert_probe_ok(*_run_probe_cmd(_probe_command(process), shell=True))
        finally:
            process.stdin.close()
    assert report["has_hits"] is True
    assert report["key_hits"] >= 1
    assert report["kinship"]["gateway"] == 1
    assert report["synthetic"]["yes"] >= 1
    note = _failure_note(report)
    assert "'gateway': 1" in note and KEY not in note


def test_probe_hostile_environment_emits_only_vocabulary_tokens():
    hostile_name = 'HostileEnv_Qz8K2vRn5Tb7Xm4Lp9Hs\n"quote"_sdkgw_name'
    hostile_value = 'HostileVal_A9xB8cD7eF6gH5iJ4kL3=eq\n"quote"_sdkgw_tok123456'
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; print('ready', flush=True); sys.stdin.read()"],
        env={"PATH": os.environ.get("PATH", ""), hostile_name: hostile_value},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as process:
        try:
            ready_status, ready_len = _wait_ready(process)
            assert ready_status == "ready", f"Hostile env target did not start: status={ready_status} len={ready_len}"
            report = _assert_probe_ok(*_run_probe("--gateway-pid", str(process.pid), "--shell-pid", str(os.getpid())))
        finally:
            process.stdin.close()
    assert _valid_probe_tokens(report)
    assert report["has_hits"] is True and report["token_hits"] >= 1
    assert report["kinship"]["gateway"] >= 1 and report["synthetic"]["no"] >= 1


def test_probe_hostile_process_name_emits_only_vocabulary_tokens(tmp_path):
    hostile_bin = tmp_path / 'hostile_proc_Qz8K2vRn5Tb7Xm4Lp9Hs=eq\n"quote"_sdkgw_bin'
    hostile_bin.symlink_to(sys.executable)
    with subprocess.Popen(
        [str(hostile_bin), "-c", "import sys; print('ready', flush=True); sys.stdin.read()"],
        env={"PATH": os.environ.get("PATH", ""), sdk.KEY_ENV: KEY},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as process:
        try:
            ready_status, ready_len = _wait_ready(process)
            assert ready_status == "ready", f"Hostile proc target did not start: status={ready_status} len={ready_len}"
            report = _assert_probe_ok(*_run_probe("--gateway-pid", str(process.pid), "--shell-pid", str(os.getpid())))
        finally:
            process.stdin.close()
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
    status, rc, report, out_len = _run_probe_cmd([sys.executable, "-c", runner, str(_PROBE_SCRIPT)])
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
    leak_status, leak_rc, leak_report, leak_len = _run_probe_cmd([sys.executable, "-c", leak_runner, str(_PROBE_SCRIPT)])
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
    monkeypatch.setattr(module, "MessagesServer", lambda replies: nullcontext(SimpleNamespace(requests=requests)))
    grant = SimpleNamespace(token="fixture-token")
    monkeypatch.setattr(module, "_start", lambda *args, **kwargs: (grant, composition, None))
    monkeypatch.setattr(module, "_probe_command", lambda *args: "true")
    manager = SimpleNamespace(prompt=lambda *args, **kwargs: None)
    check = (test_the_models_shell_finds_no_key_and_no_token_in_the_process_table
             if gateway else test_the_probe_finds_a_key_that_is_in_the_environment)
    check(tmp_path, None, manager)


@pytest.mark.installed
@_installed_dsh
def test_the_models_shell_finds_no_key_and_no_token_in_the_process_table(tmp_path, installation, manager):
    replies = []
    with MessagesServer([replies, ["done"]]) as upstream:
        grant, composition, process = _start(tmp_path, installation, manager, upstream)
        replies.append(tool("bash", {"description": "probe", "command": _probe_command(process)}))
        manager.prompt("wgw1", "go", timeout=120)
        status, report = _probe_report(upstream.requests)
        key, token, fd, unreadable = _counts(status, report)
        _assert_readable(unreadable)
    try:
        assert (key, token) == (0, 0), "the provider key or the token is readable from the process table"
        assert fd >= 1, "the probe cannot see the dsh process environment, so it proves nothing"
        assert [r["api_key"] for r in upstream.requests] == [KEY, KEY]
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
    replies = []
    with MessagesServer([replies, ["done"]]) as upstream:
        _, _, process = _start(tmp_path, installation, manager, upstream, gateway=False)
        replies.append(tool("bash", {"description": "probe", "command": _probe_command(process)}))
        manager.prompt("wgw1", "go", timeout=120)
        key, _, fd, unreadable = _counts(*_probe_report(upstream.requests))
    _assert_readable(unreadable)
    assert key >= 1 and fd == 0


@pytest.mark.installed
@_installed_dsh
def test_every_request_of_a_real_turn_is_admitted_metered_and_forwarded_with_the_key(tmp_path, installation, manager):
    replies = [Reply([tool("bash", {"description": "x", "command": "echo hi"})], usage={"input": 11, "output": 5}),
               Reply(["done"], usage={"input": 20, "output": 7})]
    with MessagesServer(replies) as upstream:
        grant, composition, _ = _start(tmp_path, installation, manager, upstream, max_requests=10)
        manager.prompt("wgw1", "go", timeout=120)
        meter = manager.gateway.usage("wgw1")
        names = sorted(item["name"] for item in upstream.requests[0]["body"]["tools"])
    assert names == sorted(sdk.WORKER_TOOLS)
    assert (meter["requests"], meter["completed"], meter["input_tokens"], meter["output_tokens"]) == (2, 2, 31, 12)
    assert meter["refused"] == {} and meter["upstream_errors"] == 0
    _assert_log_absent(composition.layout.root / "stderr.log", "LOOPER_GATEWAY")


@pytest.mark.installed
@_installed_dsh
def test_a_request_after_the_turn_is_refused_by_the_gateway_with_the_sessions_own_token(tmp_path, installation, manager):
    with MessagesServer([["done"]]) as upstream:
        grant, _, _ = _start(tmp_path, installation, manager, upstream)
        manager.prompt("wgw1", "go", timeout=120)
        assert len(upstream.requests) == 1
        response = httpx.post(grant.base_url + "/v1/messages", headers={"x-api-key": grant.token}, timeout=10,
                              content=json.dumps({"model": MODEL, "messages": []}), trust_env=False)
    assert response.status_code == 403 and response.json()["error"]["reason"] == "no_turn"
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
