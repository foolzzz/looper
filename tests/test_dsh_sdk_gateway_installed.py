"""The sdk gateway against an installed dsh and a local synthetic Messages endpoint (opt-in, no real model).

Run with LOOPER_TEST_INSTALLED_DSH=1. What a real ``dsh --profile sdk`` does when its key is a gateway token: the model's
shell cannot read the provider key from the process table, every request reaches the endpoint with the provider key
(not the token) and is metered to its session, and a request outside a turn Looper opened is refused once.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from looper.agents.runtimes import dsh_sdk_composition as sdk
from looper.agents.runtimes.dsh_sdk import SdkCapability, SessionManager, set_capability
from tests.dsh_installed_stand_in import MessagesServer, Reply, tool

pytestmark = [pytest.mark.installed, pytest.mark.skipif(os.environ.get("LOOPER_TEST_INSTALLED_DSH") != "1",
                                reason="Installed dsh verification requires LOOPER_TEST_INSTALLED_DSH=1")]
KEY = "synthetic-offline-key"
MODEL = "deepseek-flash"
# The probe prints four numbers: processes whose environment holds the key, the token prefix, the gateway fd variable,
# and (Linux) processes in the probe shell's own ancestor chain (which holds dsh) whose environment could not be read;
# other unreadable processes of the user (a login manager, a sudo wrapper) cannot hold the key and are only listed. On macOS `ps` prints the environment of the
# process too; the character class keeps the probe's own command line from matching. On Linux the environment of every
# process of this user is read from /proc/<pid>/environ (NUL-separated); an unreadable one is counted, never treated as
# "no key" (a non-dumpable process or a restrictive ptrace scope shows up there).
_PS = "ps -E -ww -x -o command="
_DARWIN_PROBE = (f"{_PS} | grep -c -e 'synthetic-offline-ke[y]'; {_PS} | grep -c -e 'sdkgw[_]'; "
                 f"{_PS} | grep -c -e 'LOOPER_GATEWAY_F[D]=' ; echo 0; true")
_HIT_METADATA = r"""
import hashlib
import json
import os
import re
import sys
from pathlib import Path

pid, root, lock_ns = map(int, sys.argv[1:])
markers = {"key": b"synthetic-offline-ke" + b"y", "token": b"sdkgw" + b"_"}

def safe_label(label):
    if any(marker in label for marker in markers.values()):
        return "<redacted>"
    return re.sub(rb"[^a-zA-Z0-9_.-]", b"?", label).decode("ascii")

def stat(pid):
    name, fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)
    fields = fields.split()
    return name.split(b" (", 1)[1], int(fields[1]), int(fields[19])

def cmdline(pid):
    return Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\0").split(b"\0")

def invokes_pytest(args):
    return args[1:3] == [b"-m", b"pytest"] or any(
        arg.rsplit(b"/", 1)[-1] in {b"pytest", b"py.test"} for arg in args[:2]
    )

def pytest_origin(parent, child_start):
    worker = source = case = None
    seen = set()
    try:
        while parent > 0 and parent not in seen:
            seen.add(parent)
            _, next_parent, start = stat(parent)
            if start > child_start:
                break
            if worker is None:
                args = cmdline(parent)
                # Local pytest-xdist workers use execnet's popen bootstrap.
                if invokes_pytest(args) or (
                    args[-2:] == [b"-c", b"import sys;exec(eval(sys.stdin.readline()))"]
                    and invokes_pytest(cmdline(next_parent))
                ):
                    worker = parent
            if worker is not None:
                try:
                    entries = Path(f"/proc/{parent}/environ").read_bytes().split(b"\0")
                except OSError:
                    entries = ()
                for entry in entries:
                    name, _, value = entry.partition(b"=")
                    if name == b"PYTEST_CURRENT_TEST":
                        source = parent
                        case = ("<redacted>" if any(marker in value for marker in markers.values())
                                else os.fsdecode(value))
                        return worker, source, case
            parent, child_start = next_parent, start
    except (OSError, ValueError, IndexError):
        pass
    return worker, source, case

name, parent, start = b"<unknown>", None, None
first_parent = None
kinship, reason = "kinship-unknown", "hit-stat-unavailable"
try:
    name, parent, start = stat(pid)
    first_parent = parent
    if pid == root:
        kinship, reason = "gateway-itself", "-"
    else:
        seen = {pid}
        while parent > 0 and parent not in seen:
            seen.add(parent)
            _, next_parent, parent_start = stat(parent)
            if parent_start > start:
                reason = "parent-started-after-hit"
                break
            if parent == root:
                kinship, reason = "gateway-descendant", "-"
                break
            parent = next_parent
        else:
            if parent == 0:
                kinship, reason = "unrelated", "-"
            else:
                reason = "parent-cycle"
except (OSError, ValueError, IndexError):
    if parent is not None:
        reason = "ancestor-stat-unavailable"

age = "unknown"
offset_ns = "unknown"
if start is not None:
    ticks = os.sysconf("SC_CLK_TCK")
    offset_ns = start * 10**9 // ticks - lock_ns
    if offset_ns >= 0:
        age = "after"
    elif offset_ns + (10**9 + ticks - 1) // ticks <= 0:
        age = "before"
    else:
        age = "same-clock-tick"

worker, source, case = pytest_origin(first_parent, start) if first_parent is not None else (None, None, None)
synthetic = markers["key"]
synthetic_sha = hashlib.sha256(synthetic).hexdigest()[:8]
for field in sys.stdin.buffer.read().splitlines():
    variable, separator, value = field.partition(b"=")
    for kind, marker in markers.items():
        if marker in field:
            if not separator or marker in variable:
                variable, value = b"unnamed", field
            value_sha = hashlib.sha256(value).hexdigest()[:8]
            equal = "yes" if value == synthetic else "no"
            print(f"probe-hit kind={kind} process={safe_label(name)} pid={pid} "
                  f"kinship={kinship} reason={reason} variable={safe_label(variable)} "
                  f"length={len(value)} start_vs_lock={age} offset_ns={offset_ns} "
                  f"value_sha256={value_sha} synthetic_sha256={synthetic_sha} equal={equal} "
                  f"pytest_worker={worker or '-'} pytest_current_test_pid={source or '-'} "
                  f"parent_chain_resolvable={'yes' if worker is not None else 'no'} "
                  f"PYTEST_CURRENT_TEST={json.dumps(case)}")
"""
_LINUX_PROBE = (
    'me=$(id -u); k=0; t=0; f=0; u=0; l=""; q=$$; anc=" "; '
    'while [ -n "$q" ] && [ "$q" -gt 0 ]; do anc="$anc$q "; q=$(sed -n "s/^PPid:[[:space:]]*//p" "/proc/$q/status" 2>/dev/null); done; '
    'read -r uptime rest </proc/uptime; echo "probe-sample uptime_s=$uptime"; '
    'for d in /proc/[0-9]*; do '
    'grep -q "^Uid:[[:space:]]*$me[[:space:]]" "$d/status" 2>/dev/null || continue; '
    "c=$(tr '\\0' '\\n' < \"$d/environ\" 2>/dev/null) || { [ -e \"$d/status\" ] && { l=\"$l ${d#/proc/}:$(cat $d/comm 2>/dev/null)\"; case \"$anc\" in *\" ${d#/proc/} \"*) u=$((u+1));; esac; }; continue; }; "
    'case "$c" in *synthetic-offline-ke""y*) k=$((k+1));; esac; '
    'case "$c" in *sdkgw""_*) t=$((t+1));; esac; '
    'case "$c" in *LOOPER_GATEWAY_F""D=*) f=$((f+1));; esac; '
    'case "$c" in *synthetic-offline-ke""y*|*sdkgw""_*) '
    f'LC_ALL=C python3 -c {shlex.quote(_HIT_METADATA)} "${{d#/proc/}}" "$gateway_pid" "$lock_ns" <<< "$c";; esac; '
    'done; echo $k; echo $t; echo $f; echo $u; echo "unreadable:$l"; true')
PROBE = _DARWIN_PROBE if sys.platform == "darwin" else _LINUX_PROBE


def _clock_ns():
    if sys.platform == "linux":
        return time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    return time.monotonic_ns()


@pytest.fixture(autouse=True)
def _one_real_dsh_at_a_time(record_property):
    """The probes scan the user's whole process table, so two of these tests (or two workers) must not overlap."""
    import fcntl
    import tempfile

    with open(Path(tempfile.gettempdir()) / "looper-dsh-gateway-installed.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lock_ns = _clock_ns()
        try:
            yield lock_ns
        finally:
            end_ns = _clock_ns()
            record_property("probe-lock", f"worker={os.environ.get('PYTEST_XDIST_WORKER', 'main')} "
                            f"acquired_ns={lock_ns} end_ns={end_ns}")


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


def _install_probe(upstream, process, lock_ns):
    command = f"gateway_pid={process.pid}; lock_ns={lock_ns}; {PROBE}"
    upstream.replies[0].append(tool("bash", {"description": "probe", "command": command}))


def _record_probe(requests, record_property):
    key, token, fd, unreadable = _counts(requests)
    for result in _tool_results(requests):
        for line in result.splitlines():
            if line.startswith(("probe-hit ", "probe-sample ")):
                record_property("probe-observation", line)
    record_property("probe-counts", f"key={key} token={token} fd={fd} unreadable={unreadable}")


def test_the_models_shell_finds_no_key_and_no_token_in_the_process_table(
    tmp_path, installation, manager, _one_real_dsh_at_a_time, record_property,
):
    with MessagesServer([[], ["done"]]) as upstream:
        grant, composition, process = _start(tmp_path, installation, manager, upstream)
        _install_probe(upstream, process, _one_real_dsh_at_a_time)
        manager.prompt("wgw1", "go", timeout=120)
        _record_probe(upstream.requests, record_property)
        key, token, fd, unreadable = _counts(upstream.requests)
        assert unreadable == 0, f"{unreadable} process environments in the dsh chain could not be read, so the probe proves nothing: {_tool_results(upstream.requests)}"
        assert (key, token) == (0, 0), "the provider key or the token is readable from the process table"
        assert fd >= 1, "the probe cannot see the dsh process environment, so it proves nothing"
        assert [r["api_key"] for r in upstream.requests] == [KEY, KEY]
        assert grant.token not in json.dumps(upstream.requests)
        composition.require_active(stderr=(composition.layout.root / "stderr.log").read_text(errors="replace"))


def test_the_probe_finds_a_key_that_is_in_the_environment(
    tmp_path, installation, manager, _one_real_dsh_at_a_time, record_property,
):
    """Positive control for the test above, and the mutation: put the key back in the environment and it goes red."""
    with MessagesServer([[], ["done"]]) as upstream:
        _, _, process = _start(tmp_path, installation, manager, upstream, gateway=False)
        _install_probe(upstream, process, _one_real_dsh_at_a_time)
        manager.prompt("wgw1", "go", timeout=120)
        _record_probe(upstream.requests, record_property)
        key, _, fd, unreadable = _counts(upstream.requests)
    assert unreadable == 0, f"{unreadable} process environments in the dsh chain could not be read: {_tool_results(upstream.requests)}"
    assert key >= 1 and fd == 0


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


def test_a_request_after_the_turn_is_refused_by_the_gateway_with_the_sessions_own_token(tmp_path, installation, manager):
    with MessagesServer([["done"]]) as upstream:
        grant, _, _ = _start(tmp_path, installation, manager, upstream)
        manager.prompt("wgw1", "go", timeout=120)
        assert len(upstream.requests) == 1
        response = httpx.post(grant.base_url + "/v1/messages", headers={"x-api-key": grant.token}, timeout=10,
                              content=json.dumps({"model": MODEL, "messages": []}), trust_env=False)
    assert response.status_code == 403 and response.json()["error"]["reason"] == "no_turn"
    assert len(upstream.requests) == 1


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
