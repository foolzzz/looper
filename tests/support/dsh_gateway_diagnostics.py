"""Keep installed gateway diagnostics at the I/O boundaries."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

import httpx

from looper.agents.runtimes import dsh_sdk_composition as sdk
from tests.dsh_installed_stand_in import MessagesServer as FullMessagesServer
from tests.dsh_installed_stand_in import tool

KEY = "synthetic-offline-key"
MODEL = "deepseek-flash"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_PROBE_SCRIPT = Path("tests/support/dsh_process_probe.py")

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


_MAX_SHAPE_LINES = 32


def _classify_probe_line(line: str) -> str:
    if line == "":
        return "empty"
    try:
        json.loads(line)
    except (ValueError, RecursionError):
        return "not_json"
    return "json_ok"


def _describe_probe_shape(text: str) -> str:
    lines = text.splitlines()
    parts = [f"{len(line)}:{_classify_probe_line(line)}" for line in lines[:_MAX_SHAPE_LINES]]
    if len(lines) > _MAX_SHAPE_LINES:
        parts.append(f"omitted={len(lines) - _MAX_SHAPE_LINES}")
    return f"lines={len(lines)} [{', '.join(parts)}]"


def _parse_probe_stdout_detail(text, *, wire=False, raw_text=None):
    shape_source = text if raw_text is None else raw_text
    lines = text.splitlines() if wire else text.strip().splitlines()
    if len(lines) != 1:
        return "multiline", None, _describe_probe_shape(shape_source)
    try:
        parsed = json.loads(lines[0])
        valid_tokens = type(parsed) is dict and _valid_probe_tokens(parsed)
    except (ValueError, RecursionError):
        return "invalid_json", None, _describe_probe_shape(shape_source)
    if not valid_tokens:
        return "invalid_vocabulary", None, None
    if parsed == {"status": "probe_error"}:
        return "probe_error", parsed, None
    if parsed.get("has_hits") in ("yes", "no"):
        parsed["has_hits"] = parsed["has_hits"] == "yes"
    elif wire:
        return "invalid_schema", None, None
    if _valid_probe_report(parsed):
        return "ok", parsed, None
    return "invalid_schema", None, None


def _parse_probe_stdout(text, *, wire=False):
    status, parsed, _ = _parse_probe_stdout_detail(text, wire=wire)
    return status, parsed


def _tool_results(body):
    # Keep malformed request data out of pytest's traceback arguments.
    try:
        found = []
        for message in body["messages"]:
            for block in message["content"] if isinstance(message["content"], list) else []:
                if block.get("type") == "tool_result":
                    content = block["content"]
                    found.append(content if type(content) is str else "".join(p.get("text", "") for p in content))
        return found
    except (AttributeError, IndexError, KeyError, TypeError):
        return []


def _unwrap_bash_tool_result(text: str) -> tuple[str, int | None]:
    # looper-dsh-bash (looper/agents/runtimes/dsh_plugins/bash/index.js) wraps
    # command output as "<stdout>\nexit code <N>". Unwrap only the exact trailer.
    if text.endswith("\nexit code 0"):
        return text.removesuffix("\nexit code 0"), 0
    if text.endswith("\nexit code 1"):
        return text.removesuffix("\nexit code 1"), 1
    return text, None


def _report_from_body_detail(body):
    results = _tool_results(body)
    if len(results) != 1:
        return "wrong_result_count", None, None
    raw = results[0]
    unwrapped, exit_code = _unwrap_bash_tool_result(raw)
    status, report, shape = _parse_probe_stdout_detail(unwrapped, raw_text=raw)
    if exit_code == 1 and status != "probe_error":
        return "multiline", None, _describe_probe_shape(raw)
    return status, report, shape


def _report_from_body(body):
    status, report, _ = _report_from_body_detail(body)
    return status, report

def _launch(tmp_path, installation, manager, upstream, *, gateway=True, session="wgw1", api_key=KEY, **register):
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    if gateway:
        grant = manager.gateway.register(session, upstream=upstream.url, api_key=api_key, model=MODEL,
                                         tools=sdk.WORKER_TOOLS, turn_open=lambda: manager.turn_open(session),
                                         **register)
        composition = sdk.compose(root=manager.session_path(session), role="worker", route="deepseek-official",
                                  model=MODEL, base_url=grant.base_url, workspace=workspace, gateway=True,
                                  inherited=_inherited(installation))
        upstream.set_token(grant.token)
        secret = grant.token.encode()
    else:  # the launch this change replaced: the key in the process environment (a positive control)
        grant, secret = None, None
        composition = sdk.compose(root=manager.session_path(session), role="worker", route="deepseek-official",
                                  model=MODEL, base_url=upstream.url, workspace=workspace,
                                  binding={sdk.KEY_ENV: api_key}, inherited=_inherited(installation))
    process = manager.start(session, cwd=workspace, provider="deepseek-official", model=MODEL, role="worker",
                            composition=composition, executable=installation.dsh, secret=secret)
    return grant, SessionLog(composition.layout.root / "stderr.log"), process.pid




@dataclass(frozen=True)
class RequestSummary:
    status: str
    report: dict | None
    key_matches: bool
    token_present: bool
    tool_names: tuple[str, ...]
    shape: str | None = None


def _summarize_request(record, token, *, api_key=KEY):
    body = record.get("body")
    status, report, shape = _report_from_body_detail(body)
    tools = body.get("tools") if type(body) is dict else None
    names = ()
    if type(tools) is list:
        names = tuple(sorted(
            item["name"] if type(item) is dict and item.get("name") in sdk.WORKER_TOOLS else "unexpected"
            for item in tools
        ))
    return RequestSummary(status, report, record.get("api_key") == api_key,
                          bool(token and token in json.dumps(record)), names, shape=shape)


class MessagesServer(FullMessagesServer):
    def __init__(self, replies, *, api_key=KEY):
        self._token = None
        self._api_key = api_key
        super().__init__(replies, reduce_request=self._summarize)

    def set_token(self, token):
        self._token = token

    def _summarize(self, record):
        return _summarize_request(record, self._token, api_key=self._api_key)


def _probe_report(requests):
    if not requests:
        return "wrong_result_count", None
    request = requests[-1]
    if isinstance(request, RequestSummary):
        return request.status, request.report
    # Synthetic requests in the fixture-only tests bypass the HTTP listener.
    return _report_from_body(request.get("body"))


def _probe_shape(requests):
    if not requests:
        return None
    request = requests[-1]
    if isinstance(request, RequestSummary):
        return request.shape
    return _report_from_body_detail(request.get("body"))[2]


def decode_request_checks(grant, upstream, *, api_key=KEY):
    # The assertions compare the same predicates as the original integration
    # test. Reconstruct their operands with literals from the match flags.
    sentinel = "fixture-token-present"
    rows = [row if isinstance(row, RequestSummary) else _summarize_request(row, grant.token, api_key=api_key)
            for row in upstream.requests]
    requests = [
        {"api_key": api_key if row.key_matches else None,
         "token_match": sentinel if row.token_present else None}
        for row in rows
    ]
    return SimpleNamespace(token=sentinel), SimpleNamespace(requests=requests)


def _launch_env():
    return {name: os.environ[name] for name in ("PATH", "LANG", "LC_ALL") if name in os.environ}


def _capture(cmd, summarize, *, timeout, env=None, shell=False):
    """Consume child output here. The caller sees only the summary and byte count."""
    try:
        proc = subprocess.run(
            cmd, cwd=_REPO_ROOT, env=_launch_env() if env is None else env, shell=shell,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
        )
        text = proc.stdout.decode("utf-8", errors="replace")
        status, result = summarize(proc.returncode, text)
        return status, proc.returncode, result, len(proc.stdout)
    except subprocess.TimeoutExpired as exc:
        return "timeout", -1, None, len(exc.output or b"")
    except Exception:
        return "check_error", -1, None, 0


def _parse_probe_process(returncode, text):
    if not text.endswith("\n"):
        return ("invalid_json" if "\n" not in text else "multiline"), None
    return _parse_probe_stdout(text, wire=True)


def _run_probe_cmd(cmd, *, timeout=15, shell=False):
    return _capture(cmd, _parse_probe_process, timeout=timeout, shell=shell)


def _run_probe(*args, timeout=15):
    return _run_probe_cmd([sys.executable, "-I", str(_PROBE_SCRIPT), *args], timeout=timeout)


def run_probe_python(source):
    return _run_probe_cmd([sys.executable, "-I", "-c", source, str(_PROBE_SCRIPT)])


def _probe_command(pid, *, key_sha256: str | None = None):
    args = [sys.executable, "-I", str(_REPO_ROOT / _PROBE_SCRIPT), "--gateway-pid", str(pid)]
    if key_sha256 is not None:
        args.extend(("--key-sha256", key_sha256))
    args.append("--shell-pid")
    return shlex.join(args) + ' "$$" 2>/dev/null'


def queue_probe(upstream, command_builder, pid, *, key_sha256: str | None = None):
    if isinstance(upstream, MessagesServer):
        command = command_builder(pid) if key_sha256 is None else command_builder(pid, key_sha256=key_sha256)
        upstream.replies[0].append(tool("bash", {"description": "probe", "command": command}))


def prompt_session(manager):
    try:
        manager.prompt("wgw1", "go", timeout=120)
        return
    except Exception:
        pass
    raise AssertionError("DSH prompt failed: status=prompt_error")


@dataclass(frozen=True, repr=False)
class Installation:
    dsh: str
    node: str


def _inherited(installation):
    return {"PATH": os.pathsep.join((str(Path(installation.node).parent), os.defpath, "/bin", "/usr/bin")),
            "LANG": "en_US.UTF-8", "NO_COLOR": "1"}


def _check_dsh_version(executable, expected, *, timeout=15):
    def summarize(returncode, text):
        if returncode != 0:
            return "nonzero", None
        return ("ok" if text.strip().removeprefix("dsh ") == expected else "mismatch"), None

    status, _, _, length = _capture([executable, "--version"], summarize, timeout=timeout)
    return status, length


def resolve_installation(expected):
    executable, node = shutil.which("dsh"), shutil.which("node")
    if not executable or not node:
        return "missing", 0, None
    status, length = _check_dsh_version(executable, expected)
    return status, length, Installation(executable, node) if status == "ok" else None


def start_session(*args, **kwargs):
    try:
        grant, log, pid = _launch(*args, **kwargs)
        return grant, log, pid
    except Exception:
        pass
    raise AssertionError("DSH session launch failed: status=launch_error")


def submit_after_turn(grant):
    try:
        response = httpx.post(grant.base_url + "/v1/messages", headers={"x-api-key": grant.token}, timeout=10,
                              json={"model": MODEL, "messages": []}, trust_env=False)
        return response.status_code, response.json()["error"]["reason"] == "no_turn"
    except Exception:
        return 0, False


def write_request_failure_case(directory, body, marker):
    (directory / "request.json").write_text(json.dumps({"body": body, "key": marker}))
    path = directory / "test_request_failure.py"
    path.write_text(
        "from tests.support.dsh_gateway_diagnostics import _probe_shape, post_request_fixture\n"
        "from tests.test_dsh_sdk_gateway_installed import _counts, _probe_report\n"
        "def test_failure():\n"
        "    requests = post_request_fixture(__file__)\n"
        "    _counts(*_probe_report(requests), shape=_probe_shape(requests))\n"
    )
    return path


def post_request_fixture(test_file):
    with MessagesServer([["done"]]) as upstream:
        fixture = json.loads(Path(test_file).with_name("request.json").read_text())
        httpx.post(upstream.url + "/v1/messages", json=fixture["body"], headers={"x-api-key": fixture["key"]},
                   timeout=10, trust_env=False)
    return upstream.requests


def inspect_target(kind, *, directory=None):
    try:
        executable = sys.executable
        env = {sdk.KEY_ENV: KEY}
        if kind == "hostile_env":
            hostile = 'Qz8K2vRn5Tb7Xm4Lp9Hs\n"quote"::set-output'
            env = {f"{hostile}_name": f"{hostile}_sdkgw_fixture" + '{"a":0}' * 9363}
        elif kind == "hostile_name":
            name = directory / 'Qz8K2vRn5Tb7Xm4Lp9Hs=eq\n"quote"::set-output'
            name.symlink_to(executable)
            executable = str(name)
        source = "import sys; print('ready', flush=True); sys.stdin.read()"
        if kind == "not_ready":
            source = "print('Qz8K2vRn5Tb7Xm4Lp9Hs', flush=True)"
        with subprocess.Popen(
            [executable, "-I", "-c", source], env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ) as process:
            try:
                line = process.stdout.readline()
                if line != b"ready\n":
                    return "not_ready", len(line), None
                if kind == "positive":
                    result = _run_probe_cmd(_probe_command(process.pid), shell=True)
                else:
                    result = _run_probe("--gateway-pid", str(process.pid), "--shell-pid", str(os.getpid()))
                return "ready", len(line), result
            finally:
                process.stdin.close()
    except Exception:
        return "check_error", 0, None


@dataclass(frozen=True, repr=False)
class SessionLog:
    path: Path


def _log_result(path, check):
    try:
        payload = path.read_bytes()
    except OSError:
        return ("missing", 0) if check == "active" else ("missing", 0, False)
    length = len(payload)
    if check == "old_marker":
        present = b"LOOPER_GATEWAY" in payload
        return ("present" if present else "absent"), length, present
    composition = sdk.SdkComposition(sdk.SdkLayout(path.parent), [], {}, (), "", "")
    try:
        composition.require_active(stderr=payload.decode("utf-8", errors="replace"))
    except sdk.PluginInactive:
        return "inactive", length
    return "active", length


def check_log(log, check):
    def summarize(returncode, text):
        if returncode != 0:
            return "check_error", None
        result = json.loads(text)
        if type(result) is not list:
            return "check_error", None
        if check == "active" and len(result) == 2 and result[0] in ("missing", "inactive", "active"):
            if type(result[1]) is int:
                return "ok", tuple(result)
        if check == "old_marker" and len(result) == 3 and result[0] in ("missing", "present", "absent"):
            if type(result[1]) is int and type(result[2]) is bool:
                return "ok", tuple(result)
        return "check_error", None

    path = log.path if isinstance(log, SessionLog) else log.layout.root / "stderr.log"
    status, _, result, length = _capture(
        [sys.executable, "-m", "tests.support.dsh_gateway_diagnostics", check, str(path)],
        summarize, timeout=15,
    )
    if status == "ok":
        return result
    return (status, length) if check == "active" else (status, length, False)


def check_pytest_failure(test_file, message, forbidden, *, timeout=30, showlocals=False, capture="fd"):
    junit = test_file.with_suffix(".xml")
    cmd = [sys.executable, "-m", "pytest", "--noconftest", "--rootdir", str(test_file.parent),
           "-o", "addopts=", "--tb=long", "--color=no", "--junitxml", str(junit),
           "-o", "junit_logging=all", "--capture", capture,
           *(["--showlocals"] if showlocals else []), str(test_file)]

    def summarize(returncode, text):
        if returncode != 1:
            return "wrong_exit", None
        (test_file.parent / "pytest-output.log").write_text(text)
        artifacts = [text]
        for tag in ("failure", "system-out", "system-err"):
            for element in ElementTree.parse(junit).iter(tag):
                artifacts.extend((element.text or "", *element.attrib.values()))
        if message not in text:
            return "missing_message", None
        if any(part in artifact for part in forbidden for artifact in artifacts):
            return "leaked", None
        return "ok", None

    env = {**_launch_env(), "PYTHONPATH": str(_REPO_ROOT), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    status, rc, _, length = _capture(cmd, summarize, timeout=timeout, env=env)
    return status, rc, length


def write_failure_case(directory, case, marker):
    (directory / f"log-{marker}").write_text(f"did not activate LOOPER_GATEWAY {marker}\n")
    (directory / f"child-output-{marker}").write_text(marker)
    test_file = directory / "test_failure.py"
    prefix = "from tests.support.dsh_gateway_diagnostics import "
    if case in ("require_active", "stderr_log_marker"):
        check = "_assert_active" if case == "require_active" else "_assert_log_absent"
        source = (f"{prefix}fixture_log\n"
                  f"from tests.test_dsh_sdk_gateway_installed import {check}\n"
                  f"def test_failure():\n    {check}(fixture_log(__file__))\n")
    else:
        source = (f"{prefix}case_result\n"
                  f"def test_failure():\n    raise AssertionError(case_result(__file__, {case!r}))\n")
    test_file.write_text(source)
    return test_file


def case_result(test_file, case):
    directory = Path(test_file).parent
    path = next(directory.glob("child-output-*"))
    source = (
        "from pathlib import Path; import sys,time; "
        "text = Path(sys.argv[1]).read_text(); "
        "print(text, flush=True); print(text, file=sys.stderr, flush=True); "
    )
    delayed = case in ("subprocess_timeout", "version_timeout")
    source += "time.sleep(15)" if delayed else "sys.exit(7)" if case == "subprocess_nonzero" else ""
    if case in ("subprocess_timeout", "subprocess_nonzero"):
        status, rc, _, length = _run_probe_cmd([sys.executable, "-I", "-c", source, str(path)],
                                               timeout=0.5 if delayed else 15)
        return f"status={status} returncode={rc} stdout_len={length}"
    if case == "target_not_ready":
        status, length, _ = inspect_target("not_ready")
        return f"status={status} stdout_len={length}"
    if case == "pytest_timeout":
        nested = directory / "test_sleeper.py"
        nested.write_text(
            "from pathlib import Path\nimport os, time\n"
            "text = next(Path(__file__).parent.glob('child-output-*')).read_bytes()\n"
            "os.write(1, text)\n"
            "os.write(2, text)\n"
            "def test_sleeper():\n"
            "    time.sleep(15)\n"
        )
        status, rc, length = check_pytest_failure(nested, "", (), timeout=2, capture="no")
        return f"status={status} returncode={rc} stdout_len={length}"
    wrapper = directory / "version_sh"
    wrapper.write_text("#!/bin/sh\nexec " + shlex.join((sys.executable, "-I", "-c", source, str(path))) + ' "$@"\n')
    wrapper.chmod(0o700)
    status, length = _check_dsh_version(str(wrapper), sdk.SUPPORTED_VERSION, timeout=0.5 if delayed else 15)
    return f"status={status} stdout_len={length}"


def fixture_log(test_file):
    return SessionLog(next(Path(test_file).parent.glob("log-*")))


def _log_main():
    try:
        check, path = sys.argv[1:]
        if check not in ("active", "old_marker"):
            raise ValueError
        print(json.dumps(_log_result(Path(path), check)), flush=True)
        return 0
    except BaseException:
        return 1


if __name__ == "__main__":
    raise SystemExit(_log_main())
