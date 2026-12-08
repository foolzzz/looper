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
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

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
    """Return only variable names and safe metadata, never values or digests."""
    hits = []
    for entry in environment.split(b"\0"):
        name, sep, value = entry.partition(b"=")
        if sep and (name == sdk.KEY_ENV.encode() or _KEY_MARKER in value or _TOKEN_PREFIX in value):
            hits.append((os.fsdecode(name), len(value), hashlib.sha256(value).digest() == key_hash))
    return hits


def _parents(pid, processes):
    seen = set()
    while pid > 0 and pid not in seen:
        yield pid
        seen.add(pid)
        process = processes.get(pid)
        pid = process.parent if process else 0


def _describe_hits(processes, hits, gateway, acquired, clock):
    for pid, variables in hits.items():
        chain = list(_parents(pid, processes))
        kinship = "unrelated"
        if pid == gateway:
            kinship = "gateway"
        elif gateway in chain:
            kinship = "descendant"
        process = processes.get(pid)
        worker = next((ancestor for ancestor in chain if ancestor in processes and
                       processes[ancestor].current_test is not None), None)
        current_test = processes[worker].current_test if worker is not None else None
        start = f"{process.started - acquired:+.6f}s" if process and process.started is not None else "unknown"
        for name, length, synthetic in variables:
            yield {
                "process": process.name if process else "unknown", "kinship": kinship,
                "variable": name, "length": length, "synthetic": "yes" if synthetic else "no",
                "pytest_worker": worker if worker is not None else "unknown",
                "PYTEST_CURRENT_TEST": current_test or "unknown", "start": start, "clock": clock,
            }


def _render_hits(hits):
    quoted = {"process", "variable", "PYTEST_CURRENT_TEST"}
    return "\n".join(
        "process hit: " + " ".join(f"{name}={json.dumps(value) if name in quoted else value}"
                                   for name, value in hit.items())
        for hit in hits
    )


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
    ticks = os.sysconf("SC_CLK_TCK")
    for directory in sorted(root.glob("[0-9]*")):
        pid = int(directory.name)
        try:
            status = dict(line.split(b":", 1) for line in (directory / "status").read_bytes().splitlines() if b":" in line)
            parent = int(status[b"PPid"])
        except (OSError, KeyError, ValueError):
            continue
        try:
            name = os.fsdecode((directory / "comm").read_bytes().rstrip(b"\n"))
        except OSError:
            name = ""
        try:
            # The second stat field is parenthesized and can contain spaces and parentheses.
            stat = (directory / "stat").read_bytes().rsplit(b")", 1)[1].split()
            started = int(stat[19]) / ticks
        except (OSError, IndexError, ValueError):
            started = None
        processes[pid] = _ProcessInfo(parent, name or "unknown", started)
        if status.get(b"Uid", b"").split()[:1] == [str(os.geteuid()).encode()]:
            user_processes.append((pid, directory, name))
    ancestors = set(_parents(shell_pid, processes))
    for pid, directory, name in user_processes:
        try:
            environment = (directory / "environ").read_bytes()
        except OSError:
            if (directory / "status").exists():
                unreadable.append(f" {pid}:{name}")
                counts[3] += pid in ancestors
            continue
        # Preserve the shell probe's process counts, including matches anywhere in the environment.
        scanned = environment.replace(b"\0", b"\n")
        for index, marker in enumerate((_KEY_MARKER, _TOKEN_PREFIX, _FD_MARKER)):
            counts[index] += marker in scanned
        if variables := _match_environment(environment, key_hash):
            hits[pid] = variables
        try:
            argv = (directory / "cmdline").read_bytes().split(b"\0")
        except OSError:
            argv = []
        processes[pid].current_test = _pytest_test(environment, argv)
    return counts, "unreadable:" + "".join(unreadable), processes, hits


def _darwin_arguments(libc, pid):
    # ps -E flattens argv and environment into one string. KERN_PROCARGS2 supplies the
    # NUL boundaries so a space or an "=" in a value cannot invent a variable or leak it.
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2, pid
    size = ctypes.c_size_t()
    if libc.sysctl(mib, len(mib), None, ctypes.byref(size), None, 0) or size.value < 4:
        return [], b""
    data = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, len(mib), data, ctypes.byref(size), None, 0) or size.value < 4:
        return [], b""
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


def _darwin_probe(key_hash):
    counts = [0, 0, 0, 0]
    processes, hits = {}, {}
    libc, libproc = ctypes.CDLL(None), ctypes.CDLL("/usr/lib/libproc.dylib")
    workers = {}
    for index, marker in enumerate((_KEY_MARKER, _TOKEN_PREFIX, _FD_MARKER)):
        for row in _ps("-E", "-ww", "-x", "-o", "pid=", "-o", "command="):
            if marker in row:
                counts[index] += 1
                if index < 2 and (pid_field := row.split(None, 1)[0]).isdigit():
                    pid = int(pid_field)
                    argv, environment = _darwin_arguments(libc, pid)
                    if variables := _match_environment(environment, key_hash):
                        hits.setdefault(pid, set()).update(variables)
                    workers[pid] = _pytest_test(environment, argv)
    for row in _ps("-ww", "-x", "-o", "pid=", "-o", "ppid=", "-o", "comm="):
        fields = row.split(None, 2)
        if len(fields) != 3 or not all(field.isdigit() for field in fields[:2]):
            continue
        pid, parent = map(int, fields[:2])
        command = fields[2]
        if pid not in workers:
            argv, environment = _darwin_arguments(libc, pid)
            if variables := _match_environment(environment, key_hash):
                hits.setdefault(pid, set()).update(variables)
            workers[pid] = _pytest_test(environment, argv)
        started = _darwin_start_time(libproc, pid) if pid in hits else None
        processes[pid] = _ProcessInfo(parent, os.path.basename(os.fsdecode(command)), started, workers[pid])
    hits = {pid: sorted(variables) for pid, variables in hits.items()}
    return counts, None, processes, hits


def _probe(gateway, acquired, key_hash, worker_pid, current_test, shell_pid):
    if sys.platform == "darwin":
        counts, unreadable, processes, hits = _darwin_probe(key_hash)
    else:
        counts, unreadable, processes, hits = _linux_probe(key_hash, shell_pid)
    if worker_pid in processes:
        processes[worker_pid].current_test = current_test
    return counts, unreadable, list(_describe_hits(processes, hits, gateway, acquired, _CLOCK))


def _print_probe(gateway, acquired, worker_pid, current_test, shell_pid):
    counts, unreadable, lines = _probe(int(gateway), float(acquired), hashlib.sha256(KEY.encode()).digest(),
                                       int(worker_pid), current_test, int(shell_pid))
    print(*counts, sep="\n")
    if unreadable is not None:
        print(unreadable)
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
    found = []
    for message in requests[-1]["body"]["messages"]:
        for block in message["content"] if isinstance(message["content"], list) else []:
            if block.get("type") == "tool_result":
                content = block["content"]
                found.append(content if isinstance(content, str) else "".join(p.get("text", "") for p in content))
    return found


def _counts(requests):
    [text] = _tool_results(requests)
    numbers = [line.strip() for line in text.splitlines() if line.strip().isdigit()]
    return [int(n) for n in numbers[:4]]


def test_probe_diagnostics_redact_foreign_values():
    foreign = b"Qz8K2vRn5Tb7Xm4Lp9Hs"
    key_hash = hashlib.sha256(KEY.encode()).digest()
    hit = _match_environment(sdk.KEY_ENV.encode() + b"=" + foreign, key_hash)
    rendered = _render_hits(_describe_hits(
        {21: _ProcessInfo(19, "python", 11.25), 19: _ProcessInfo(1, "pytest", 8, "tests/test_example.py::test_it (call)")},
        {21: hit}, 20, 10, "CLOCK_BOOTTIME",
    ))
    assert f"length={len(foreign)} synthetic=no" in rendered
    assert all(foreign[i:i + 5].decode() not in rendered for i in range(len(foreign) - 4))
    assert hashlib.sha256(foreign).hexdigest() not in rendered
    assert foreign.decode() not in rendered
    assert KEY not in rendered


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
    assert "test_probe_diagnostics_positive_control (call)" in line
    assert "unknown" not in line and KEY not in line
    assert hits[0]["start"].startswith("+")
    key, token, *_ = map(int, output.splitlines()[:4])
    with pytest.raises(AssertionError) as failure, _diagnose_failure(output):
        assert (key, token) == (0, 0)
    [note] = failure.value.__notes__
    assert line in note
    print(line)


def test_probe_diagnostics_stay_quiet_without_hits(capsys, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "_probe", lambda *args: ([0, 0, 1, 0], "unreadable:", []))
    _print_probe("12", "1.0", "10", "test (call)", "11")
    output = capsys.readouterr().out
    assert output == "0\n0\n1\n0\nunreadable:\n"
    with _diagnose_failure(output):
        assert (0, 0) == (0, 0)
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""
    print(f"quiet probe stdout={output!r}; assertion stdout={captured.out!r}, stderr={captured.err!r}")


def test_linux_probe_diagnostics_follow_parent_pids(tmp_path):
    worker_test = b"PYTEST_CURRENT_TEST=tests/test_example.py::test_it (call)"
    for pid, parent, name, argv, environment in [
        (10, 1, b"python", b"python\0-m\0pytest", worker_test),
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
    assert counts == [1, 1, 1, 0] and unreadable == "unreadable:"
    descendant, unrelated = _describe_hits(processes, hits, 20, 10, "CLOCK_BOOTTIME")
    assert descendant["kinship"] == "descendant" and unrelated["kinship"] == "unrelated"
    assert descendant["variable"] == "OTHER" and descendant["synthetic"] == "no"
    assert unrelated["variable"] == sdk.KEY_ENV and unrelated["synthetic"] == "yes"
    assert descendant["pytest_worker"] == unrelated["pytest_worker"] == 10
    assert descendant["PYTEST_CURRENT_TEST"] == unrelated["PYTEST_CURRENT_TEST"] == (
        "tests/test_example.py::test_it (call)"
    )
    assert descendant["process"] == "bash" and descendant["start"].startswith("-")


def _probe_hits(probe_output):
    for line in probe_output.splitlines():
        if line.startswith(_PAYLOAD):
            return json.loads(line.removeprefix(_PAYLOAD))
    return []


@contextmanager
def _diagnose_failure(probe_output):
    hits = _probe_hits(probe_output)
    try:
        yield
    except AssertionError as error:
        error.add_note(_render_hits(hits) or "No process hit metadata was available.")
        raise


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
        key, token, fd, unreadable = _counts(upstream.requests)
        [probe_output] = _tool_results(upstream.requests)
        assert unreadable == 0, f"{unreadable} process environments in the dsh chain could not be read, so the probe proves nothing: {probe_output.split(_PAYLOAD, 1)[0]}"
    with _diagnose_failure(probe_output):
        assert (key, token) == (0, 0), "the provider key or the token is readable from the process table"
    assert fd >= 1, "the probe cannot see the dsh process environment, so it proves nothing"
    assert [r["api_key"] for r in upstream.requests] == [KEY, KEY]
    assert grant.token not in json.dumps(upstream.requests)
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
        key, _, fd, unreadable = _counts(upstream.requests)
    [probe_output] = _tool_results(upstream.requests)
    assert unreadable == 0, f"{unreadable} process environments in the dsh chain could not be read, so the probe proves nothing: {probe_output.split(_PAYLOAD, 1)[0]}"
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
