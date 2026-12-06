"""Process confinement policy text. Live seatbelt execution runs only when the host allows it."""
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from looper.agents import process_confinement as pc
from looper.agents import self_check
from looper.agents.action_levels import ActionLevel
from looper.db import connection, system_settings


def _tree(tmp_path: Path):
    home = tmp_path / "home"
    runtime = tmp_path / "runtime"
    work = home / "code" / "proj"
    ops = runtime / "ops"
    for path in (home, work, ops):
        path.mkdir(parents=True, exist_ok=True)
    token = ops / "operator-token"
    token.write_text("secret\n", encoding="utf-8")
    prompt = work / "prompt.txt"
    prompt.write_text("do the task\n", encoding="utf-8")
    return home, runtime, work, ops, token, prompt


def _request(tmp_path: Path, **kwargs):
    home, runtime, work, ops, _token, prompt = _tree(tmp_path)
    values = dict(mode=pc.ConfinementMode.ENFORCED, runtime_root=runtime, work_dir=work, home=home,
                  database_url="postgresql://postgres@127.0.0.1:59991/app", ops_path=ops, prompt_file=prompt,
                  role="worker", auth="claude-api-key")
    values.update(kwargs)
    return pc.ConfinementRequest(**values)


def test_the_only_default_is_off_and_launches_are_not_wrapped():
    assert pc.DEFAULT_MODE is pc.ConfinementMode.OFF
    assert pc.APPLIED_TO_LAUNCHES is False
    assert pc.policy_view()["applied_to_launches"] is False
    request = pc.ConfinementRequest(mode=pc.ConfinementMode.OFF, runtime_root=Path("/rt"), work_dir=Path("/work"),
                                    home=Path("/home"))
    plan = pc.plan_for(request)
    assert plan.reason is pc.ConfinementReason.OK and plan.applied is False
    assert plan.detail == "the switch is off"
    assert pc.wrap(["/bin/echo", "hi"], plan) == ["/bin/echo", "hi"]


def test_confined_worker_cannot_read_ops_or_operator_token(tmp_path):
    home, runtime, work, ops, token, prompt = _tree(tmp_path)
    request = pc.ConfinementRequest(
        mode=pc.ConfinementMode.ENFORCED, runtime_root=runtime, work_dir=work, home=home,
        database_url="postgresql://postgres@127.0.0.1:59991/app", ops_path=ops, prompt_file=prompt,
        role="worker", auth="claude-api-key")
    profile = pc.seatbelt_profile(request)
    runtime_real = os.path.realpath(runtime)
    assert os.path.realpath(token).startswith(runtime_real + os.sep)
    assert os.path.realpath(ops).startswith(runtime_real + os.sep)
    deny = f"(deny file-read* (subpath {json.dumps(runtime_real)}))"
    assert deny in profile
    assert profile.index(deny) < profile.index(f"(allow file-read* (literal {json.dumps(os.path.realpath(prompt))}))")
    assert "SIGKILL" not in profile
    args = pc.render_bwrap(pc._rules(request))
    assert args[:3] == ("--dev-bind", "/", "/")
    assert "--tmpfs" in args and runtime_real in args
    assert "/dev/null" in args


def test_confined_worker_cannot_connect_db_port_loopback_or_lan(tmp_path):
    request = _request(tmp_path, database_url="postgresql://app@10.1.2.3:59991/app")
    profile = pc.seatbelt_profile(request)
    assert '(deny network-outbound (remote tcp "*:59991"))' in profile
    assert "localhost:59991" not in profile
    assert "127.0.0.1:59991" not in profile
    assert "SIGKILL" not in profile
    ports, sockets = pc.parse_database_endpoints("postgresql://app@10.1.2.3:59991/app")
    assert ports == (59991,) and sockets == ()
    ports, sockets = pc.parse_database_endpoints("postgresql://app@127.0.0.1:59991,10.1.2.3:59991/app")
    assert 59991 in ports and any(path.endswith("/.s.PGSQL.59991") for path in sockets)


def test_confined_worker_cannot_connect_pg_or_docker_socket(tmp_path):
    request = _request(tmp_path)
    profile = pc.seatbelt_profile(request)
    pg_sock = "/tmp/.s.PGSQL.59991"
    assert f"(deny network-outbound (remote unix-socket (literal {json.dumps(pg_sock)})))" in profile
    docker = "/var/run/docker.sock"
    expected = os.path.realpath(docker) if os.path.exists(docker) else docker
    assert f"(literal {json.dumps(expected)})" in profile
    assert "SIGKILL" not in profile


def test_a_normal_project_directory_is_allowed_and_overlap_is_refused(tmp_path):
    allowed = pc.plan_for(_request(tmp_path))
    assert allowed.reason is not pc.ConfinementReason.PATH_OVERLAP_REFUSED
    home, runtime, _work, ops, _token, _prompt = _tree(tmp_path / "other")
    for work in (home, runtime, ops, ops / "nested", home / ".aws"):
        work.mkdir(parents=True, exist_ok=True)
        refused = pc.plan_for(_request(tmp_path / "other", work_dir=work, home=home, runtime_root=runtime, ops_path=ops))
        assert refused.reason is pc.ConfinementReason.PATH_OVERLAP_REFUSED, work
    nested = runtime / "worktrees" / "proj"
    nested.mkdir(parents=True)
    kept = pc.plan_for(_request(tmp_path / "other", work_dir=nested, home=home, runtime_root=runtime, ops_path=ops))
    assert kept.reason is not pc.ConfinementReason.PATH_OVERLAP_REFUSED


def test_exemption_wins_and_a_shell_sandbox_conflicts(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    request = _request(tmp_path, home=home, work_dir=home, exempt=True)
    plan = pc.plan_for(request)
    assert plan.reason is pc.ConfinementReason.EXEMPT and plan.applied is False
    assert pc.wrap(["/bin/echo"], plan) == ["/bin/echo"]
    conflict = pc.plan_for(_request(tmp_path, shell_sandbox=True))
    assert conflict.reason is pc.ConfinementReason.CONFINEMENT_CONFLICT
    with pytest.raises(pc.ConfinementError):
        pc.wrap(["/bin/echo"], conflict)


def test_missing_or_illegal_database_configuration_is_not_applied(tmp_path):
    missing = pc.plan_for(_request(tmp_path, database_url=None))
    assert missing.reason is pc.ConfinementReason.CONFIG_UNRESOLVABLE and missing.applied is False
    with pytest.raises(pc.ConfinementError) as raised:
        pc.parse_database_endpoints("postgresql://app@127.0.0.1:0/app")
    assert raised.value.reason is pc.ConfinementReason.CONFIG_UNRESOLVABLE


def _home_path(request, relative: str) -> str:
    return str(Path(os.path.realpath(request.home)) / relative)


def test_worker_keeps_dev_credentials_and_oauth_keychain_only(tmp_path):
    worker_request = _request(tmp_path, role="worker", auth="claude-api-key")
    worker = pc.seatbelt_profile(worker_request)
    reviewer_request = _request(tmp_path / "reviewer", role="reviewer", auth="claude-api-key")
    reviewer = pc.seatbelt_profile(reviewer_request)
    assert f"(subpath {json.dumps(_home_path(worker_request, '.ssh'))})" not in worker
    assert f"(deny file-read* (subpath {json.dumps(_home_path(reviewer_request, '.ssh'))}))" in reviewer
    oauth_request = _request(tmp_path / "oauth", auth="claude-subscription")
    oauth = pc.seatbelt_profile(oauth_request)
    keychain = json.dumps(_home_path(oauth_request, "Library/Keychains"))
    assert f"(allow file-read* (subpath {keychain}))" in oauth
    assert f"(deny file-read* (subpath {keychain}))" not in oauth
    denied = json.dumps(_home_path(worker_request, "Library/Keychains"))
    assert f"(deny file-read* (subpath {denied}))" in worker


def test_enforced_plan_prefixes_the_host_tool_without_running_it(tmp_path):
    plan = pc.plan_for(_request(tmp_path))
    if plan.applied:
        wrapped = pc.wrap(["/usr/bin/true"], plan)
        assert wrapped[0] in {pc.SANDBOX_EXEC, "bwrap"}
        assert wrapped[-1] == "/usr/bin/true"
        assert "/usr/bin/true" in wrapped
    else:
        with pytest.raises(pc.ConfinementError):
            pc.wrap(["/usr/bin/true"], plan)


def test_import_refusal_blocks_only_weakening_values():
    assert pc.import_refusal("mode", "off") == "import refuses to turn process confinement off"
    assert pc.import_refusal("mode", None) == "import refuses to turn process confinement off"
    assert pc.import_refusal("mode", "enforced") is None
    assert pc.import_refusal("exemption", "exempt") == "import refuses a project sandbox exemption"
    assert pc.import_refusal("exemption", None) is None


def test_preflight_rejects_passthrough_launcher(tmp_path):
    script = tmp_path / "passthrough"
    script.write_text("#!/bin/sh\nshift 2\nexec \"$@\"\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    pc._SUCCESS_CACHE.clear()
    assert pc.preflight(mechanism="macos-seatbelt", executable=str(script)) is False


def test_preflight_probe_profile_uses_the_resolved_symlink_root(monkeypatch):
    """A probe directory reached through a symlink still puts the resolved path in the rules.

    Seatbelt matches the path the kernel resolves. The assertions read the generated rule text
    and the bubblewrap path arguments, so the test does not run sandbox-exec and Linux CI runs it.
    """
    base = Path(tempfile.mkdtemp(prefix="looper-probe-"))
    captured: list[list[str]] = []
    links: list[Path] = []

    class _Keep:
        def __init__(self, path: str):
            self.path = path

        def __enter__(self) -> str:
            return self.path

        def __exit__(self, *_exc) -> bool:
            return False

    def _linked_temp(*_args, **_kwargs):
        real = base / f"real{len(links)}"
        real.mkdir()
        link = base / f"via{len(links)}"
        link.symlink_to(real, target_is_directory=True)
        links.append(link)
        return _Keep(str(link))

    def _capture(command, **_kwargs):
        captured.append([str(part) for part in command])
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(pc.tempfile, "TemporaryDirectory", _linked_temp)
    monkeypatch.setattr(pc.subprocess, "run", _capture)
    try:
        pc._run_preflight("macos-seatbelt", "/usr/bin/false")
        pc._run_preflight("linux-bwrap-fs", "/usr/bin/false")
        assert len(captured) == 2 and len(links) == 2
        profile = captured[0][2]
        seatbelt_root = os.path.realpath(links[0])
        assert seatbelt_root != str(links[0])
        denied = str(Path(seatbelt_root) / "denied")
        unix_path = str(Path(seatbelt_root) / "denied.sock")
        assert f"(deny file-read* (subpath {json.dumps(denied)}))" in profile
        assert f"(literal {json.dumps(unix_path)})" in profile
        assert str(links[0] / "denied") not in profile
        bwrap_root = os.path.realpath(links[1])
        denied_file = str(Path(bwrap_root) / "denied" / "secret")
        bwrap_unix = str(Path(bwrap_root) / "denied.sock")
        assert denied_file in captured[1]
        assert bwrap_unix in captured[1]
        assert all(str(links[1] / "denied") not in part for part in captured[1])
    finally:
        shutil.rmtree(base)


def _sandbox_applies() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        done = subprocess.run([pc.SANDBOX_EXEC, "-p", "(version 1)\n(allow default)\n", "/bin/echo", "ok"],
                              capture_output=True, timeout=5, check=False)
    except OSError:
        return False
    return done.returncode == 0 and done.stdout.strip() == b"ok"


def test_the_profile_lets_setuid_ps_leave_the_sandbox(tmp_path):
    """Every Seatbelt profile allows /bin/ps to exec outside the sandbox. Bubblewrap does not hide it."""
    request = _request(tmp_path)
    rule = '(allow process-exec (literal "/bin/ps") (with no-sandbox))'
    assert pc.SETUID_PS_EXEC == rule
    assert rule in pc.seatbelt_profile(request)
    reviewer = pc.seatbelt_profile(_request(tmp_path / "reviewer", role="reviewer", auth="claude-subscription"))
    assert rule in reviewer
    bwrap = pc.render_bwrap(pc._rules(request))
    assert bwrap[:3] == ("--dev-bind", "/", "/")
    assert "/bin/ps" not in bwrap


def test_a_confined_launch_can_run_ps(tmp_path):
    """Run the process-identity command inside a confined launch. Skip off macOS."""
    if sys.platform != "darwin":
        pytest.skip("setuid /bin/ps outside Seatbelt applies on macOS only")
    if not _sandbox_applies():
        pytest.skip("sandbox-exec cannot apply a profile in this process")
    request = _request(tmp_path)
    plan = pc.plan_for(request)
    assert plan.applied and pc.SETUID_PS_EXEC in plan.profile
    wrapped = pc.wrap(["ps", "-o", "stat=,lstart=", "-p", str(os.getpid())], plan)
    done = subprocess.run(wrapped, capture_output=True, timeout=20, check=False, text=True)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip()


def test_live_seatbelt_can_read_the_prompt_and_not_the_runtime_root(tmp_path):
    """Profile assertions above do not need this. Skip the launch when the kernel refuses sandbox_apply."""
    if not _sandbox_applies():
        pytest.skip("sandbox-exec cannot apply a profile in this process")
    request = _request(tmp_path)
    plan = pc.plan_for(request)
    assert plan.applied and plan.profile
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import pathlib, sys\n"
        "runtime, prompt = sys.argv[1:]\n"
        "try:\n"
        "    pathlib.Path(runtime, 'ops', 'operator-token').read_text()\n"
        "    denied = 'readable'\n"
        "except OSError:\n"
        "    denied = 'hidden'\n"
        "print(denied, pathlib.Path(prompt).read_text().strip())\n",
        encoding="utf-8")
    wrapped = pc.wrap([sys.executable, str(probe), str(request.runtime_root), str(request.prompt_file)], plan)
    done = subprocess.run(wrapped, capture_output=True, timeout=20, check=False, text=True)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "hidden do the task"


def test_launch_modules_do_not_reference_process_confinement():
    root = Path(pc.__file__).parent
    for relative in ("tiers/worker.py", "kept_run.py", "runtimes/dsh.py", "runtimes/dsh_sdk/worker.py"):
        assert "process_confinement" not in (root / relative).read_text(encoding="utf-8")


def test_operations_are_operator_only_and_absent_from_manager_tools():
    from looper.agents import api_v1
    from looper.agents.ops.service import MANAGER_TOOLS

    names = {tool.name for tool in MANAGER_TOOLS}
    expected = {
        "process_confinement.get": ActionLevel.INSIDE,
        "process_confinement.update": ActionLevel.MACHINE,
        "project_sandbox.get": ActionLevel.INSIDE,
        "project_sandbox.update": ActionLevel.MACHINE,
    }
    for operation_id, level in expected.items():
        operation = next(item for item in api_v1.operations() if item.operation_id == operation_id)
        assert operation.operator_only and operation.tool is None
        assert operation.level is level
        assert 0 < len(operation.summary) <= 120 and operation.description.startswith(operation.summary)
        assert operation.operation_id not in names
        assert operation_id not in names


def _patch_settings(monkeypatch, stored):
    monkeypatch.setattr(connection, "get_pool", lambda: object())

    async def get_settings(keys, pool=None):
        return stored

    monkeypatch.setattr(system_settings, "get_settings", get_settings)


def test_self_check_is_ok_when_the_switch_is_off(monkeypatch):
    _patch_settings(monkeypatch, {})

    def refuse(**_kwargs):
        raise AssertionError("preflight")

    monkeypatch.setattr(pc, "preflight", refuse)
    monkeypatch.setattr(pc, "host_status", refuse)
    check = __import__("asyncio").run(self_check.check_process_confinement(True, "postgresql://unused"))
    assert check.id == "process_confinement" and check.status == self_check.OK
    assert check.detail == "the switch is off"


def test_self_check_skips_without_a_database(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("settings")

    monkeypatch.setattr(system_settings, "get_settings", refuse)
    check = __import__("asyncio").run(self_check.check_process_confinement(False, ""))
    assert check.status == self_check.SKIP
    assert check.detail == "not checked: database unavailable"


def test_self_check_fails_loudly_when_enforced_and_the_host_cannot(monkeypatch, caplog):
    _patch_settings(monkeypatch, {pc.MODE_KEY: "enforced"})
    monkeypatch.setattr(pc, "host_status", lambda **_kwargs: {
        "platform": "darwin", "mechanism": "macos-seatbelt", "self_check": "fail",
        "detail": "the host cannot enforce process confinement"})
    with caplog.at_level(logging.ERROR):
        check = __import__("asyncio").run(self_check.check_process_confinement(True, "postgresql://unused"))
    assert check.status == self_check.FAIL
    assert "looper doctor" in check.fix and "looper serve" not in check.fix
    assert any(record.levelno >= logging.ERROR and "Process confinement" in record.message for record in caplog.records)


def test_self_check_warns_that_linux_does_not_block_tcp(monkeypatch):
    _patch_settings(monkeypatch, {pc.MODE_KEY: "enforced"})
    monkeypatch.setattr(pc, "host_status", lambda **_kwargs: {
        "platform": "linux", "mechanism": "linux-bwrap-fs", "self_check": "ok",
        "detail": f"the host can build a process confinement policy. {pc.LINUX_TCP_LIMIT}"})
    check = __import__("asyncio").run(self_check.check_process_confinement(True, "postgresql://unused"))
    assert check.status == self_check.WARN and pc.LINUX_TCP_LIMIT in check.detail


def test_an_invalid_stored_mode_stays_off_without_a_probe(monkeypatch):
    _patch_settings(monkeypatch, {pc.MODE_KEY: "sometimes"})

    def refuse(**_kwargs):
        raise AssertionError("preflight")

    monkeypatch.setattr(pc, "preflight", refuse)
    check = __import__("asyncio").run(self_check.check_process_confinement(True, "postgresql://unused"))
    assert check.status == self_check.OK and "invalid" in check.detail
