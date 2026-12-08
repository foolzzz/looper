"""The sdk gateway against an installed dsh and a local synthetic Messages endpoint (opt-in, no real model).

Run with LOOPER_TEST_INSTALLED_DSH=1. What a real ``dsh --profile sdk`` does when its key is a gateway token: the model's
shell cannot read the provider key from the process table, every request reaches the endpoint with the provider key
(not the token) and is metered to its session, and a request outside a turn Looper opened is refused once.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shlex
import shutil
import struct
import subprocess
import sys
import time
from contextlib import nullcontext
from dataclasses import dataclass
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
_KEY_MARKER = KEY.encode()
_TOKEN_PREFIX = b"sdkgw_"
_FD_MARKER = b"LOOPER_GATEWAY_FD="
_CLOCK = "CLOCK_REALTIME" if sys.platform == "darwin" else "CLOCK_BOOTTIME"
_PAYLOAD = "process hit metadata: "
_PROCESS_NAMES = frozenset({"python", "python3", "python3.11", "pytest", "py.test", "node", "dsh", "sh", "bash"})
_VARIABLE_NAMES = frozenset({sdk.KEY_ENV, "ANTHROPIC_AUTH_TOKEN", sdk.GATEWAY_FD_ENV})
_UNSUPPORTED = -1


def _clock():
    if sys.platform == "darwin":
        return time.time()
    # /proc/<pid>/stat reports whole ticks. Use the same resolution so a
    # process started just after acquisition cannot appear to predate the lock.
    ticks = os.sysconf("SC_CLK_TCK")
    return int(time.clock_gettime(time.CLOCK_BOOTTIME) * ticks) / ticks


@dataclass
class _ProcessInfo:
    parent: int
    name: str
    started: float | None
    current_test: str | None = None


def _match_environment(environment, key_hash):
    """Collect raw names, value lengths and synthetic-key matches for local classification."""
    hits = []
    for entry in environment.split(b"\0"):
        name, sep, value = entry.partition(b"=")
        if sep and (name == sdk.KEY_ENV.encode() or _KEY_MARKER in value or _TOKEN_PREFIX in value):
            hits.append((name, len(value), hashlib.sha256(value).digest() == key_hash))
    return hits


def _parents(pid, processes):
    seen = set()
    while pid > 0 and pid not in seen:
        yield pid
        seen.add(pid)
        process = processes.get(pid)
        pid = process.parent if process else 0


def _describe_hits(processes, hits, gateway, acquired, clock, worker_pid, expected_test):
    for pid, variables in hits.items():
        chain = list(_parents(pid, processes))
        root = processes.get(chain[-1]) if chain else None
        kinship = "unrelated" if root and root.parent == 0 else "unknown"
        if pid == gateway:
            kinship = "gateway"
        elif gateway in chain:
            kinship = "descendant"
        process = processes.get(pid)
        worker = next((ancestor for ancestor in chain if ancestor in processes and
                       processes[ancestor].current_test is not None), None)
        current_test = processes[worker].current_test if worker is not None else None
        start = round((process.started - acquired) * 1_000_000) if process and process.started is not None else None
        for name, length, synthetic in variables:
            yield {
                "pid": pid, "process": process.name if process and process.name in _PROCESS_NAMES else "other",
                "kinship": kinship,
                "variable": os.fsdecode(name) if os.fsdecode(name) in _VARIABLE_NAMES else "other",
                "length": length, "synthetic": "yes" if synthetic else "no",
                "pytest_worker": worker,
                "PYTEST_CURRENT_TEST": "self" if worker == worker_pid and current_test == expected_test else "unknown",
                "start": start, "clock": clock,
            }


def _render_hits(hits):
    # Treat tool output as untrusted even when it looks like one of our records.
    lines = []
    labels = {
        "process": (*_PROCESS_NAMES, "other"),
        "kinship": ("gateway", "descendant", "unrelated", "unknown"),
        "variable": (*_VARIABLE_NAMES, "other"),
        "synthetic": ("yes", "no"),
        "PYTEST_CURRENT_TEST": ("self", "unknown"),
        "clock": ("CLOCK_REALTIME", "CLOCK_BOOTTIME"),
    }
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        integers = ("pid", "length", "pytest_worker", "start")
        if any(type(hit.get(name)) is not int for name in integers[:2]):
            continue
        if any(hit.get(name) is not None and type(hit[name]) is not int for name in integers[2:]):
            continue
        if any(hit.get(name) not in allowed for name, allowed in labels.items()):
            continue
        start = hit.get("start")
        try:
            start_label = f"{start / 1_000_000:+.6f}s" if start is not None else "unknown"
        except OverflowError:
            continue
        worker = hit.get("pytest_worker")
        lines.append(
            f'process hit: pid={hit["pid"]} process="{hit["process"]}" kinship={hit["kinship"]} '
            f'variable="{hit["variable"]}" length={hit["length"]} synthetic={hit["synthetic"]} '
            f'pytest_worker={worker if worker is not None else "unknown"} '
            f'PYTEST_CURRENT_TEST="{hit["PYTEST_CURRENT_TEST"]}" start={start_label} clock={hit["clock"]}'
        )
    return "\n".join(lines)


def _pytest_test(environment, argv):
    # A child can inherit PYTEST_CURRENT_TEST. Confirm a pytest launcher before
    # treating the process itself as a worker. The current worker is known by PID.
    launch = argv[:2]
    script = any(os.path.basename(arg) in (b"pytest", b"py.test") for arg in launch)
    module = argv[1:3] == [b"-m", b"pytest"]
    if not (script or module):
        return None
    for entry in environment.split(b"\0"):
        if entry.startswith(b"PYTEST_CURRENT_TEST="):
            return os.fsdecode(entry.split(b"=", 1)[1])
    return ""


def _linux_probe(key_hash, shell_pid, root=Path("/proc")):
    processes, hits, user_processes, unreadable = {}, {}, [], []
    counts = [0, 0, 0, 0]
    for directory in sorted(root.glob("[0-9]*")):
        pid = int(directory.name)
        try:
            status = dict(line.split(b":", 1) for line in (directory / "status").read_bytes().splitlines() if b":" in line)
            parent = int(status[b"PPid"])
        except (OSError, KeyError, ValueError):
            continue
        processes[pid] = _ProcessInfo(parent, "", None)
        if status.get(b"Uid", b"").split()[:1] == [str(os.geteuid()).encode()]:
            user_processes.append((pid, directory))
    ancestors = set(_parents(shell_pid, processes))
    candidates = {}
    for pid, directory in user_processes:
        try:
            environment = (directory / "environ").read_bytes()
        except OSError:
            if (directory / "status").exists():
                unreadable.append(pid)
                counts[3] += pid in ancestors
            continue
        # Preserve the shell probe's process counts, including matches anywhere in the environment.
        scanned = environment.replace(b"\0", b"\n")
        for index, marker in enumerate((_KEY_MARKER, _TOKEN_PREFIX, _FD_MARKER)):
            counts[index] += marker in scanned
        if sdk.KEY_ENV.encode() + b"=" in scanned or _KEY_MARKER in scanned or _TOKEN_PREFIX in scanned:
            candidates[pid] = environment
    if not any(counts[:2]):
        return counts, unreadable, processes, hits
    ticks = os.sysconf("SC_CLK_TCK")
    for pid, environment in candidates.items():
        if variables := _match_environment(environment, key_hash):
            hits[pid] = variables
            directory = root / str(pid)
            try:
                processes[pid].name = os.fsdecode((directory / "comm").read_bytes().rstrip(b"\n"))
            except OSError:
                pass
            try:
                # The second stat field is parenthesized and can contain spaces and parentheses.
                stat = (directory / "stat").read_bytes().rsplit(b")", 1)[1].split()
                processes[pid].started = int(stat[19]) / ticks
            except (OSError, IndexError, ValueError):
                pass
    for pid in {ancestor for hit in hits for ancestor in _parents(hit, processes)} & processes.keys():
        directory = root / str(pid)
        try:
            argv = (directory / "cmdline").read_bytes().split(b"\0")
            environment = candidates[pid] if pid in candidates else (directory / "environ").read_bytes()
        except OSError:
            continue
        processes[pid].current_test = _pytest_test(environment, argv)
    return counts, unreadable, processes, hits


def _darwin_arguments(libc, pid):
    # ps -E flattens argv and environment into one string. KERN_PROCARGS2 supplies the
    # NUL boundaries so a space or an "=" in a value cannot invent a variable or leak it.
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2, pid
    size = ctypes.c_size_t()
    if libc.sysctl(mib, len(mib), None, ctypes.byref(size), None, 0) or size.value < 4:
        return None
    data = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, len(mib), data, ctypes.byref(size), None, 0) or size.value < 4:
        return None
    argc, = struct.unpack_from("=i", data)
    _, _, arguments = data.raw[4:size.value].partition(b"\0")
    fields = arguments.lstrip(b"\0").split(b"\0", argc)
    return fields[:argc], b"\0".join(fields[argc:])


def _darwin_start_time(libproc, pid):
    # PROC_PIDTBSDINFO ends with the start time as seconds and microseconds
    # since the Unix epoch. ps lstart rounds down to a whole second.
    layout = struct.Struct("=120xQQ")
    data = ctypes.create_string_buffer(layout.size)
    if libproc.proc_pidinfo(pid, 3, ctypes.c_uint64(0), data, len(data)) != len(data):
        return None
    seconds, microseconds = layout.unpack(data)
    return seconds + microseconds / 1_000_000


def _ps(*args):
    return subprocess.check_output(("ps", *args), env={**os.environ, "LC_ALL": "C"}).split(b"\n")


def _darwin_probe(key_hash, shell_pid, gateway):
    counts = [0, 0, 0, _UNSUPPORTED]
    processes, hits = {}, {}
    libc = ctypes.CDLL(None)
    for index, marker in enumerate((_KEY_MARKER, _TOKEN_PREFIX, _FD_MARKER)):
        counts[index] = sum(marker in row for row in _ps("-E", "-ww", "-x", "-o", "pid=", "-o", "command="))
    has_hits = any(counts[:2])
    command_column = ("-o", "comm=") if has_hits else ()
    for row in _ps("-ww", "-x", "-o", "pid=", "-o", "ppid=", *command_column):
        fields = row.split(None, 2)
        if len(fields) < 2 or not all(field.isdigit() for field in fields[:2]):
            continue
        pid, parent = map(int, fields[:2])
        name = os.path.basename(os.fsdecode(fields[2])) if has_hits and len(fields) == 3 else ""
        processes[pid] = _ProcessInfo(parent, name, None)
    chain = list(_parents(shell_pid, processes))
    unreadable = []
    arguments = {}
    # The compatibility count covers the observable shell-to-gateway chain.
    # A missing link leaves the count unavailable; an attempted read can fail.
    if gateway in chain and gateway in processes:
        for pid in chain[:chain.index(gateway) + 1]:
            arguments[pid] = _darwin_arguments(libc, pid)
            if arguments[pid] is None:
                unreadable.append(pid)
        counts[3] = len(unreadable)
    if not has_hits:
        return counts, unreadable, processes, hits
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    for pid, process in processes.items():
        if pid not in arguments:
            arguments[pid] = _darwin_arguments(libc, pid)
        if arguments[pid] is None:
            continue
        argv, environment = arguments[pid]
        if variables := _match_environment(environment, key_hash):
            hits[pid] = variables
            process.started = _darwin_start_time(libproc, pid)
        process.current_test = _pytest_test(environment, argv)
    return counts, unreadable, processes, hits


def _probe(gateway, acquired, key_hash, worker_pid, current_test, shell_pid):
    if sys.platform == "darwin":
        counts, unreadable, processes, hits = _darwin_probe(key_hash, shell_pid, gateway)
    else:
        counts, unreadable, processes, hits = _linux_probe(key_hash, shell_pid)
    lines = []
    if any(counts[:2]):
        if worker_pid in processes:
            # PYTEST_CURRENT_TEST is assigned after startup and may not be in the OS snapshot.
            processes[worker_pid].current_test = current_test
        lines = list(_describe_hits(processes, hits, gateway, acquired, _CLOCK, worker_pid, current_test))
    return counts, unreadable, lines


def _print_probe(gateway, acquired, worker_pid, current_test, shell_pid):
    counts, unreadable, lines = _probe(int(gateway), float(acquired), hashlib.sha256(KEY.encode()).digest(),
                                       int(worker_pid), current_test, int(shell_pid))
    print(*counts, sep="\n")
    if unreadable and (any(counts[:2]) or (sys.platform != "darwin" and counts[3] > 0)):
        print("unreadable:", *unreadable)
    if any(counts[:2]) and lines:
        print(_PAYLOAD + json.dumps(lines))


def _probe_command(process, acquired):
    code = ("import sys; sys.path.insert(0, sys.argv.pop(1)); "
            "from tests.test_dsh_sdk_gateway_installed import _print_probe; _print_probe(*sys.argv[1:])")
    return shlex.join((sys.executable, "-c", code, str(Path(__file__).resolve().parents[1]), str(process.pid),
                       str(acquired), str(os.getpid()),
                       os.environ["PYTEST_CURRENT_TEST"])) + ' "$$"'


@pytest.fixture(autouse=True)
def _one_real_dsh_at_a_time():
    """The probes scan the user's whole process table, so two of these tests (or two workers) must not overlap."""
    import fcntl
    import tempfile

    with open(Path(tempfile.gettempdir()) / "looper-dsh-gateway-installed.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield _clock()


@pytest.fixture
def installation():
    executable, node = shutil.which("dsh"), shutil.which("node")
    if not executable or not node:
        pytest.skip(f"GAP: installed dsh {sdk.SUPPORTED_VERSION} and Node are required; no replacement/download")
    version = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=15)
    if version.returncode != 0 or version.stdout.strip().removeprefix("dsh ") != sdk.SUPPORTED_VERSION:
        pytest.skip(f"GAP: exact dsh {sdk.SUPPORTED_VERSION} unavailable; no substitution")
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


def _probe_counters(requests):
    results = _tool_results(requests)
    numbers = []
    if len(results) == 1:
        for line in results[0].splitlines():
            line = line.strip()
            if len(line) <= 20 and line.isascii() and (line.isdigit() or line == str(_UNSUPPORTED)):
                numbers.append(int(line))
    return len(results), numbers


def _counts(result_count, numbers):
    if result_count != 1:
        raise AssertionError("Expected one shell probe result.")
    if len(numbers) < 4:
        raise AssertionError("Expected four shell probe counters.")
    return numbers[:4]


def _assert_readable(unreadable):
    if sys.platform == "darwin":
        return
    message = ("Process-chain environment visibility is unavailable." if unreadable == _UNSUPPORTED
               else f"{unreadable} process environments in the dsh chain could not be read.")
    assert unreadable == 0, message


@pytest.mark.parametrize(("outputs", "message"), [
    ([], "Expected one shell probe result."),
    (["0\n0\n1\n0", "0\n0\n1\n0"], "Expected one shell probe result."),
    (["0\n0\n1"], "Expected four shell probe counters."),
], ids=["no-result", "two-results", "short-counters"])
def test_probe_failure_traceback_redacts_request(outputs, message, tmp_path):
    marker = "CoordSyntheticMarker9x7"
    requests = [{"api_key": marker, "body": {"messages": [{"content": [
        {"type": "tool_result", "content": output} for output in outputs
    ]}]}}]
    test_file = tmp_path / "test_probe_failure.py"
    test_file.write_text(
        "from tests.test_dsh_sdk_gateway_installed import _counts, _probe_counters\n"
        f"REQUESTS = {requests!r}\n"
        "def test_probe_failure():\n"
        "    requests = REQUESTS\n"
        "    _counts(*_probe_counters(requests))\n"
    )
    config = Path(__file__).resolve().parents[1] / "pyproject.toml"
    failure = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", str(config), "-o", "addopts=", "--tb=long", "--color=no", str(test_file)],
        capture_output=True, text=True, timeout=30,
    )
    rendered = failure.stdout + failure.stderr
    assert failure.returncode == pytest.ExitCode.TESTS_FAILED
    fixed_failure = f"AssertionError: {message}" in rendered
    assert fixed_failure, "The probe did not fail with its fixed message."
    leaked = any(part in rendered for part in (
        "requests = [", marker, hashlib.sha256(marker.encode()).hexdigest(),
        *(marker[i:i + 5] for i in range(len(marker) - 4)),
    ))
    assert not leaked, "The probe traceback exposed the synthetic request marker or request list."


def test_probe_counters_accept_malformed_requests_without_raising():
    malformed = [{"body": {"messages": [{"content": [{"type": "tool_result", "content": [None]}]}]}}]
    assert _probe_counters(malformed) == (0, [])


@pytest.mark.parametrize("field", ["value", "variable", "process", "worker"])
def test_probe_diagnostics_redact_foreign_values(field, capsys, monkeypatch):
    foreign = "Qz8K2vRn5Tb7Xm4Lp9Hs"
    if field == "value":
        foreign += "N"
        assert len(foreign) == len(KEY)
    key_hash = hashlib.sha256(KEY.encode()).digest()
    environment = {
        "value": sdk.KEY_ENV.encode() + b"=" + foreign.encode(),
        "variable": foreign.encode() + b"=" + _TOKEN_PREFIX + b"offline",
    }.get(field, sdk.KEY_ENV.encode() + b"=" + KEY.encode())
    node_id = foreign if field == "worker" else "foreign test (call)"
    worker_test = _pytest_test(b"PYTEST_CURRENT_TEST=" + node_id.encode(), [b"python", b"-m", b"pytest"])
    processes = {
        21: _ProcessInfo(19, foreign if field == "process" else "python", 11.25),
        19: _ProcessInfo(0, "pytest", 8, worker_test),
    }
    hits = list(_describe_hits(processes, {21: _match_environment(environment, key_hash)},
                               20, 10, "CLOCK_BOOTTIME", 10, "own test (call)"))
    monkeypatch.setattr(sys.modules[__name__], "_probe", lambda *args: ([1, 0, 0, 0], [], hits))
    _print_probe("20", "10", "10", "own test (call)", "11")
    output = capsys.readouterr().out
    note = _failure_note(output)
    for rendered in (output, note):
        leaked = any(part in rendered for part in (
            foreign, hashlib.sha256(foreign.encode()).hexdigest(),
            *(foreign[i:i + 5] for i in range(len(foreign) - 4)),
        ))
        assert not leaked, f"diagnostic exposed the synthetic {field} marker"
        assert KEY not in rendered
    assert 'PYTEST_CURRENT_TEST="unknown"' in note and "pytest_worker=19" in note
    if field == "value":
        assert f"length={len(foreign)} synthetic=no" in note


@pytest.mark.parametrize(("pid", "node_id"), [(19, "own test (call)"), (10, "foreign test (call)")])
def test_probe_diagnostics_requires_own_pid_and_node_id(pid, node_id):
    [hit] = _describe_hits({pid: _ProcessInfo(0, "pytest", None, node_id)},
                           {pid: [(sdk.KEY_ENV.encode(), 12, True)]},
                           20, 10, "CLOCK_BOOTTIME", 10, "own test (call)")
    assert hit["pytest_worker"] == pid
    assert hit["PYTEST_CURRENT_TEST"] == "unknown"


@pytest.mark.parametrize("field", ["process", "variable", "PYTEST_CURRENT_TEST", "start", "pid", "extra"])
def test_probe_failure_note_discards_untrusted_payload_fields(field):
    record = next(_describe_hits({21: _ProcessInfo(0, "python", 11.25)}, {21: [(sdk.KEY_ENV.encode(), 12, True)]},
                                 21, 10, "CLOCK_BOOTTIME", 10, "own test (call)"))
    record[field] = "untrusted field"
    output = "untrusted prefix\n" + _PAYLOAD + json.dumps([record])
    note = _failure_note(output)
    leaked = "untrusted" in note
    assert not leaked, "The failure note relayed tool text."


def test_probe_diagnostics_positive_control(_one_real_dsh_at_a_time):
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; print('ready', flush=True); sys.stdin.read()"],
        env={sdk.KEY_ENV: KEY}, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    ) as process:
        try:
            assert process.stdout.readline() == b"ready\n"
            output = subprocess.check_output(
                _probe_command(process, _one_real_dsh_at_a_time), shell=True, text=True, timeout=15,
            )
        finally:
            process.stdin.close()
    hits = [hit for hit in _probe_hits(output) if hit["kinship"] == "gateway"]
    assert len(hits) == 1
    line = _render_hits(hits)
    assert f'variable="{sdk.KEY_ENV}" length={len(KEY)} synthetic=yes' in line
    assert f"pytest_worker={os.getpid()}" in line
    assert 'PYTEST_CURRENT_TEST="self"' in line
    assert "unknown" not in line and KEY not in line
    assert hits[0]["start"] >= 0
    key = int(output.splitlines()[0])
    assert key >= 1
    assert line in _failure_note(output)


def test_probe_diagnostics_stay_quiet_without_hits(capsys, monkeypatch):
    hit = next(_describe_hits({12: _ProcessInfo(0, "python", 1.0)}, {12: [(sdk.KEY_ENV.encode(), 12, True)]},
                              12, 1, "CLOCK_BOOTTIME", 10, "own test (call)"))
    monkeypatch.setattr(sys.modules[__name__], "_probe", lambda *args: ([0, 0, 1, 0], [], [hit]))
    _print_probe("12", "1.0", "10", "test (call)", "11")
    captured = capsys.readouterr()
    assert captured.out == "0\n0\n1\n0\n"
    assert captured.err == ""


def test_linux_probe_diagnostics_follow_parent_pids(tmp_path):
    worker_test = b"PYTEST_CURRENT_TEST=tests/test_example.py::test_it (call)"
    for pid, parent, name, argv, environment in [
        (10, 0, b"python", b"python\0-m\0pytest", worker_test),
        (20, 10, b"node", b"node\0dsh", b"LOOPER_GATEWAY_FD=3"),
        (22, 20, b"bash", b"bash", b"OTHER=" + _TOKEN_PREFIX + b"offline\0" + worker_test),
        (30, 10, b"node", b"node", sdk.KEY_ENV.encode() + b"=" + KEY.encode()),
    ]:
        directory = tmp_path / str(pid)
        directory.mkdir()
        (directory / "status").write_text(f"PPid:\t{parent}\nUid:\t{os.geteuid()}\t{os.geteuid()}\n")
        (directory / "comm").write_bytes(name + b"\n")
        (directory / "stat").write_bytes(b"0 (space ) name) S " + b"0 " * 18 + b"1")
        (directory / "cmdline").write_bytes(argv)
        (directory / "environ").write_bytes(environment)
    counts, unreadable, processes, hits = _linux_probe(hashlib.sha256(KEY.encode()).digest(), 22, tmp_path)
    assert counts == [1, 1, 1, 0] and unreadable == []
    descendant, unrelated = _describe_hits(processes, hits, 20, 10, "CLOCK_BOOTTIME", 10,
                                           "tests/test_example.py::test_it (call)")
    assert descendant["kinship"] == "descendant" and unrelated["kinship"] == "unrelated"
    assert descendant["variable"] == "other" and descendant["synthetic"] == "no"
    assert unrelated["variable"] == sdk.KEY_ENV and unrelated["synthetic"] == "yes"
    assert descendant["pytest_worker"] == unrelated["pytest_worker"] == 10
    assert descendant["PYTEST_CURRENT_TEST"] == unrelated["PYTEST_CURRENT_TEST"] == "self"
    assert descendant["process"] == "bash" and descendant["start"] < 0


@pytest.mark.parametrize("processes", [{}, {21: _ProcessInfo(19, "python", None)},
                                        {21: _ProcessInfo(21, "python", None)}])
def test_probe_reports_unknown_for_incomplete_ancestry(processes):
    [hit] = _describe_hits(processes, {21: [(sdk.KEY_ENV.encode(), 12, True)]},
                           20, 10, "CLOCK_BOOTTIME", 10, "own test (call)")
    assert hit["kinship"] == "unknown"


def test_linux_probe_lists_only_unreadable_pids(tmp_path, capsys, monkeypatch):
    directory = tmp_path / "12"
    directory.mkdir()
    (directory / "status").write_text(f"PPid:\t0\nUid:\t{os.geteuid()}\n")
    (directory / "comm").write_text("Qz8K2vRn5Tb7Xm4Lp9Hs")
    counts, unreadable, _, _ = _linux_probe(hashlib.sha256(KEY.encode()).digest(), 12, tmp_path)
    monkeypatch.setattr(sys.modules[__name__], "_probe", lambda *args: (counts, unreadable, []))
    monkeypatch.setattr(sys.modules[__name__], "sys", SimpleNamespace(platform="linux"))
    _print_probe("12", "1.0", "10", "test (call)", "12")
    assert capsys.readouterr().out == "0\n0\n0\n1\nunreadable: 12\n"


@pytest.mark.parametrize("hit", [False, True], ids=["passing", "credential-hit"])
def test_linux_probe_reports_outside_chain_read_failure_only_on_hit(tmp_path, capsys, monkeypatch, hit):
    for pid in (12, 20):
        directory = tmp_path / str(pid)
        directory.mkdir()
        (directory / "status").write_text(f"PPid:\t0\nUid:\t{os.geteuid()}\n")
    environment = _FD_MARKER + b"3"
    if hit:
        environment += b"\0" + sdk.KEY_ENV.encode() + b"=" + KEY.encode()
    (tmp_path / "12" / "environ").write_bytes(environment)
    module = sys.modules[__name__]
    linux_probe = _linux_probe
    monkeypatch.setattr(module, "_linux_probe", lambda key_hash, pid: linux_probe(key_hash, pid, tmp_path))
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="linux"))
    _print_probe("12", "1.0", "10", "test (call)", "12")
    captured = capsys.readouterr()
    if hit:
        assert "unreadable: 20\n" in captured.out
        assert _probe_hits(captured.out)
    else:
        assert captured.out == "0\n0\n1\n0\n"
        assert not _probe_hits(captured.out)
    assert captured.err == ""


@pytest.mark.parametrize(("shell_pid", "failed_pid", "expected", "state"), [
    (40, None, -1, "unsupported"), (22, 20, 1, "read failed"), (22, None, 0, "verified zero"),
], ids=["unsupported", "read-failed", "verified-zero"])
def test_darwin_probe_distinguishes_chain_read_states(monkeypatch, shell_pid, failed_pid, expected, state):
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "_ps", lambda *args: [b"22 20 bash", b"20 10 node"] if "ppid=" in args else [])
    monkeypatch.setattr(module, "_darwin_arguments", lambda libc, pid: None if pid == failed_pid else ([], b""))
    counts, unreadable, _, hits = _darwin_probe(hashlib.sha256(KEY.encode()).digest(), shell_pid, 20)
    assert counts == [0, 0, 0, expected] and not hits
    assert unreadable == ([] if failed_pid is None else [failed_pid])
    assert f"Process-chain visibility: {state}." in _failure_note("", counts[3])


@pytest.mark.parametrize("gateway", [True, False], ids=["gateway", "positive-control"])
def test_darwin_unreadable_chain_does_not_gate_probe(tmp_path, monkeypatch, gateway):
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="darwin"))
    output = "0\n0\n1\n1" if gateway else "1\n0\n0\n1"
    requests = [
        {"api_key": KEY},
        {"api_key": KEY, "body": {"messages": [{"content": [{"type": "tool_result", "content": output}]}]}},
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
    check(tmp_path, None, manager, 0)


def _probe_hits(probe_output):
    for line in probe_output.splitlines():
        if line.startswith(_PAYLOAD):
            try:
                hits = json.loads(line.removeprefix(_PAYLOAD))
            except (ValueError, RecursionError):
                return []
            return hits if isinstance(hits, list) else []
    return []


def _failure_note(probe_output, unreadable=None):
    note = _render_hits(_probe_hits(probe_output)) or "No process hit metadata was available."
    if unreadable is None:
        return note
    state = "unsupported" if unreadable == _UNSUPPORTED else "read failed" if unreadable else "verified zero"
    return f"{note}\nProcess-chain visibility: {state}."


@pytest.mark.installed
@_installed_dsh
def test_the_models_shell_finds_no_key_and_no_token_in_the_process_table(
    tmp_path, installation, manager, _one_real_dsh_at_a_time,
):
    replies = []
    with MessagesServer([replies, ["done"]]) as upstream:
        grant, composition, process = _start(tmp_path, installation, manager, upstream)
        replies.append(tool("bash", {"description": "probe", "command": _probe_command(process, _one_real_dsh_at_a_time)}))
        manager.prompt("wgw1", "go", timeout=120)
        key, token, fd, unreadable = _counts(*_probe_counters(upstream.requests))
        _assert_readable(unreadable)
    try:
        assert (key, token) == (0, 0), "the provider key or the token is readable from the process table"
    except AssertionError as error:
        [probe_output] = _tool_results(upstream.requests)
        error.add_note(_failure_note(probe_output, unreadable if sys.platform == "darwin" else None))
        raise
    assert fd >= 1, "the probe cannot see the dsh process environment, so it proves nothing"
    headers_match = [r["api_key"] for r in upstream.requests] == [KEY, KEY]
    assert headers_match, "The upstream requests did not both carry the synthetic provider key."
    token_absent = grant.token not in json.dumps(upstream.requests)
    assert token_absent, "The gateway token appeared in an upstream request."
    composition.require_active(stderr=(composition.layout.root / "stderr.log").read_text(errors="replace"))


@pytest.mark.installed
@_installed_dsh
def test_the_probe_finds_a_key_that_is_in_the_environment(tmp_path, installation, manager, _one_real_dsh_at_a_time):
    """Positive control for the test above, and the mutation: put the key back in the environment and it goes red."""
    replies = []
    with MessagesServer([replies, ["done"]]) as upstream:
        _, _, process = _start(tmp_path, installation, manager, upstream, gateway=False)
        replies.append(tool("bash", {"description": "probe", "command": _probe_command(process, _one_real_dsh_at_a_time)}))
        manager.prompt("wgw1", "go", timeout=120)
        key, _, fd, unreadable = _counts(*_probe_counters(upstream.requests))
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
    assert "LOOPER_GATEWAY" not in (composition.layout.root / "stderr.log").read_text(errors="replace")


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
