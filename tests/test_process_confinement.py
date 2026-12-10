"""Process confinement policy text. Live seatbelt execution runs only when the host allows it."""
import errno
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


def test_default_off_keeps_launches_unwrapped():
    assert pc.DEFAULT_MODE is pc.ConfinementMode.OFF
    assert pc.policy_view()["applied_to_launches"] is True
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
    assert "--unshare-pid" in args and "--proc" in args


def test_bwrap_masks_existing_credentials_with_their_mount_type(tmp_path):
    request = _request(tmp_path)
    client = request.home / ".config" / "looper"
    client.mkdir(parents=True)
    (client / "client.json").write_text("synthetic")
    credentials = request.home / ".vault-token"
    credentials.write_text("synthetic")
    args = pc.render_bwrap(pc._rules(request))
    client_arg = args.index(str(client.resolve()))
    token_arg = args.index(str(credentials.resolve()))
    assert args[client_arg - 1] == "--tmpfs"
    assert args[token_arg - 2:token_arg] == ("--ro-bind", "/dev/null")
    assert str(request.home.resolve() / ".loopx") not in args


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
        if plan.mechanism == "linux-bwrap-fs":
            assert os.path.isabs(wrapped[0]) and wrapped[0] == plan.launcher
        else:
            assert wrapped[0] == pc.SANDBOX_EXEC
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


@pytest.mark.parametrize("role", ["worker", "reviewer"])
def test_seatbelt_keeps_process_inspection_inside_the_boundary(tmp_path, role):
    profile = pc.seatbelt_profile(_request(tmp_path, role=role))
    deny = "(deny process-info*)"
    same = "(allow process-info* (target same-sandbox))"
    assert profile.index(deny) < profile.index(same)
    assert "no-sandbox" not in profile


def _other_task_file(runtime: Path) -> Path:
    """A file inside the runtime root that no separate deny and no grant of this run names.

    It is not under ``ops/`` and not a credential path. Only the whole-runtime-root read deny
    covers it. Removing that deny makes the sandboxed read succeed.
    """
    path = runtime / "worktrees" / "other-task" / "notes.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("other-task\n", encoding="utf-8")
    return path


def _read_probe(tmp_path: Path) -> Path:
    probe = tmp_path / "read-probe.py"
    probe.write_text(
        "import pathlib, sys\n"
        "target, prompt = sys.argv[1:]\n"
        "try:\n"
        "    print('readable', pathlib.Path(target).read_text().strip())\n"
        "except OSError as exc:\n"
        "    print('errno', exc.errno)\n"
        "print(pathlib.Path(prompt).read_text().strip())\n",
        encoding="utf-8")
    return probe


def _probe_read(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, timeout=20, check=False, text=True)


@pytest.mark.darwin_kernel
def test_live_seatbelt_can_read_the_prompt_and_not_the_runtime_root(tmp_path):
    """The whole runtime root is unreadable, including a file no other rule names.

    An unsandboxed run reads that file. The generated profile returns a permission error
    and still reads the named prompt. Skip the launch when the kernel refuses sandbox_apply.
    """
    if not _sandbox_applies():
        pytest.skip("sandbox-exec cannot apply a profile in this process")
    request = _request(tmp_path)
    ordinary = _other_task_file(request.runtime_root)
    runtime_real = os.path.realpath(request.runtime_root)
    ordinary_real = os.path.realpath(ordinary)
    assert ordinary_real.startswith(runtime_real + os.sep)
    assert not ordinary_real.startswith(os.path.realpath(request.runtime_root / "ops") + os.sep)
    assert ordinary.read_text(encoding="utf-8") == "other-task\n"
    plan = pc.plan_for(request)
    assert plan.applied and plan.profile
    probe = _read_probe(tmp_path)
    command = [sys.executable, str(probe), str(ordinary), str(request.prompt_file)]
    plain = _probe_read(command)
    assert plain.returncode == 0, plain.stderr
    assert plain.stdout.splitlines() == ["readable other-task", "do the task"]
    done = _probe_read(pc.wrap(command, plan))
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert lines[0] in {f"errno {errno.EPERM}", f"errno {errno.EACCES}"}, done.stdout
    assert lines[1] == "do the task"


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


def _passing_probe_report(**overrides):
    report = {"allowed_read": True, "denied_read": False, "procargs_denied": True,
              "procargs_status": "denied"}
    report.update(overrides)
    return report


def _capture_probe(monkeypatch, report):
    captured: list[list[str]] = []

    def fake_run(command, **_kwargs):
        command = [str(part) for part in command]
        captured.append(command)
        assert Path(command[-2]).read_text(encoding="utf-8") == "confinement probe"
        Path(command[-1]).write_text(json.dumps(report), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(pc.subprocess, "run", fake_run)
    return captured


def test_a_refused_generated_policy_is_a_confinement_error(tmp_path, monkeypatch):
    """A launcher that refuses the generated profile is a typed error, not a bare child exit."""
    script = tmp_path / "refuse-sandbox"
    script.write_text("#!/bin/sh\necho 'sandbox_apply: Operation not permitted' >&2\nexit 71\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(pc, "SANDBOX_EXEC", str(script))
    monkeypatch.setattr(pc.sys, "platform", "darwin")
    with pytest.raises(pc.ConfinementError) as raised:
        pc.prepare_launch(_request(tmp_path))
    assert raised.value.reason is pc.ConfinementReason.PREFLIGHT_FAILED
    assert "71" in raised.value.detail or "refused" in raised.value.detail


def test_prepare_launch_probes_the_generated_profile(tmp_path, monkeypatch):
    """Launch preparation applies this request's profile, not the reduced host probe."""
    monkeypatch.setattr(pc.sys, "platform", "darwin")
    monkeypatch.setattr(pc.os, "access", lambda *_args, **_kwargs: True)
    captured = _capture_probe(monkeypatch, _passing_probe_report())
    request = _request(tmp_path)
    plan = pc.prepare_launch(request)
    assert plan.applied and captured
    profile = captured[0][2]
    runtime = os.path.realpath(request.runtime_root)
    assert f"(deny file-read* (subpath {json.dumps(runtime)}))" in profile
    assert '(deny network-outbound (remote tcp "*:59991"))' in profile
    assert "no-sandbox" not in profile
    assert '(deny sysctl-read (sysctl-name-prefix "kern.procargs"))' in profile


def test_linux_wrapper_uses_the_verified_absolute_bwrap(tmp_path, monkeypatch):
    """The wrapper keeps the bwrap path checked at plan time. It does not look PATH up again."""
    monkeypatch.setattr(pc.sys, "platform", "linux")
    monkeypatch.setattr(pc.shutil, "which", lambda name: "/usr/local/bin/bwrap" if name == "bwrap" else None)
    original = pc.os.path.realpath

    def realpath(path, *, strict=False):
        if str(path).endswith("bwrap"):
            return "/opt/bwrap/bin/bwrap"
        return original(path, strict=strict)

    monkeypatch.setattr(pc.os.path, "realpath", realpath)
    monkeypatch.setattr(pc.os, "access", lambda *_args, **_kwargs: True)
    plan = pc.plan_for(_request(tmp_path))
    assert plan.applied and plan.launcher == "/opt/bwrap/bin/bwrap"
    wrapped = pc.wrap(["/bin/true"], plan)
    assert wrapped[0] == "/opt/bwrap/bin/bwrap"
    assert wrapped[1:4] == ["--dev-bind", "/", "/"]


@pytest.mark.darwin_kernel
def test_generated_policy_positive_and_negative_controls(tmp_path):
    """The generated Seatbelt profile can read the task file and cannot read the runtime root."""
    if sys.platform != "darwin":
        pytest.skip("generated Seatbelt controls run on macOS only")
    if not _sandbox_applies():
        pytest.skip("sandbox-exec cannot apply a profile in this process; nested Seatbelt is refused")
    plan = pc.prepare_launch(_request(tmp_path))
    assert plan.applied and plan.reason is pc.ConfinementReason.OK


def test_generated_bwrap_policy_positive_and_negative_controls(tmp_path):
    """Bubblewrap hides a runtime-root file that no other rule names, and still reads the prompt.

    The unsandboxed control reads that file. Under the generated plan the same read fails
    (the tree is hidden) while the named prompt stays readable.
    """
    if shutil.which("bwrap") is None:
        pytest.skip("bubblewrap is not installed")
    if not sys.platform.startswith("linux"):
        pytest.skip("bubblewrap policy controls run on Linux")
    request = _request(tmp_path)
    ordinary = _other_task_file(request.runtime_root)
    assert ordinary.read_text(encoding="utf-8") == "other-task\n"
    plan = pc.prepare_launch(request)
    assert plan.applied and plan.launcher and os.path.isabs(plan.launcher)
    probe = _read_probe(tmp_path)
    command = [sys.executable, str(probe), str(ordinary), str(request.prompt_file)]
    plain = _probe_read(command)
    assert plain.returncode == 0, plain.stderr
    assert plain.stdout.splitlines() == ["readable other-task", "do the task"]
    done = _probe_read(pc.wrap(command, plan))
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert lines[0] in {f"errno {errno.ENOENT}", f"errno {errno.EPERM}", f"errno {errno.EACCES}"}, done.stdout
    assert lines[0] != "readable other-task"
    assert lines[1] == "do the task"


def test_an_ancestor_or_file_allow_cannot_reopen_a_denied_path(tmp_path):
    """A directory allow that contains a denied path, or a file allow inside one, is refused."""
    home, runtime, _work, ops, _token, _prompt = _tree(tmp_path)
    config = home / ".config"
    (config / "looper").mkdir(parents=True)
    (config / "obs-cli").mkdir()
    ancestor = pc.plan_for(_request(tmp_path, read_dirs=(config,)))
    assert ancestor.reason is pc.ConfinementReason.PATH_OVERLAP_REFUSED
    secret = ops / "server.toml"
    secret.write_text("dsn\n", encoding="utf-8")
    file_allow = pc.plan_for(_request(tmp_path, prompt_file=secret))
    assert file_allow.reason is pc.ConfinementReason.PATH_OVERLAP_REFUSED
    login = home / ".codex" / "auth.json"
    login.parent.mkdir()
    login.write_text("{}\n", encoding="utf-8")
    kept = pc.plan_for(_request(tmp_path, auth="codex-login", login_file=login))
    assert kept.reason is not pc.ConfinementReason.PATH_OVERLAP_REFUSED


@pytest.mark.parametrize("field,relative,directory", [
    ("runtime_homes", ".local/cursor-agent/runs/current", True),
    ("library_read_dirs", ".local/library/" + "a" * 64, True),
    ("extra_read_files", ".local/outbound-hook/current.json", False),
])
def test_worker_allow_inputs_cannot_reopen_extra_denials(tmp_path, field, relative, directory):
    _, runtime, *_ = _tree(tmp_path)
    allowance = runtime / relative
    if directory:
        allowance.mkdir(parents=True)
    else:
        allowance.parent.mkdir(parents=True)
        allowance.write_text("synthetic")
    request = _request(tmp_path, **{field: (allowance,)})
    assert pc._rules(request).reason is pc.ConfinementReason.OK
    plan = pc.plan_for(_request(tmp_path, extra_denials=(allowance,), **{field: (allowance,)}))
    assert plan.reason is pc.ConfinementReason.PATH_OVERLAP_REFUSED


@pytest.mark.parametrize("field", ["runtime_homes", "library_read_dirs", "extra_read_files", "auth_read_files"])
def test_worker_grants_cannot_reopen_other_runtime_state(tmp_path, field):
    _, runtime, *_ = _tree(tmp_path)
    state = runtime / "backups" / "other.json"
    state.parent.mkdir()
    state.write_text("{}")
    plan = pc.plan_for(_request(tmp_path, **{field: (state,)}))
    assert plan.reason is pc.ConfinementReason.PATH_OVERLAP_REFUSED


def test_library_links_must_stay_in_the_selected_library_dirs(tmp_path):
    _, runtime, *_ = _tree(tmp_path)
    library = runtime / ".local" / "library"
    plugin, skill = library / ("a" * 64), library / ("b" * 64)
    plugin.mkdir(parents=True)
    skill.mkdir()
    (plugin / "skill").symlink_to(skill, target_is_directory=True)
    assert pc._rules(_request(tmp_path, library_read_dirs=(plugin, skill))).reason is pc.ConfinementReason.OK
    assert pc._rules(_request(tmp_path, library_read_dirs=(plugin,))).reason is (
        pc.ConfinementReason.PATH_OVERLAP_REFUSED)


def test_worker_auth_allow_remains_a_file_exception(tmp_path):
    home, *_ = _tree(tmp_path)
    auth_dir = home / ".ttadk"
    auth_dir.mkdir()
    auth_file = auth_dir / "auth.json"
    auth_file.write_text("{}")
    allowed = _request(tmp_path, extra_denials=(auth_dir,), auth_read_files=(auth_file,))
    profile = pc.seatbelt_profile(allowed)
    assert f'(deny file-read* (subpath {json.dumps(str(auth_dir.resolve()))}))' in profile
    assert f'(allow file-read* (literal {json.dumps(str(auth_file.resolve()))}))' in profile


def test_protected_paths_cover_aliases_client_directories_and_container_sockets(tmp_path):
    """Every protected spelling is in the Seatbelt profile and the bubblewrap plan."""
    home, runtime, work, ops, _token, prompt = _tree(tmp_path)
    real_aws = tmp_path / "real-aws"
    real_aws.mkdir()
    (real_aws / "credentials").write_text("secret\n", encoding="utf-8")
    link = home / ".aws"
    link.symlink_to(real_aws, target_is_directory=True)
    xdg = tmp_path / "xdg"
    (xdg / "looper").mkdir(parents=True)
    (xdg / "obs-cli").mkdir()
    (home / ".colima" / "other").mkdir(parents=True)
    other_colima = home / ".colima" / "other" / "docker.sock"
    other_colima.write_text("", encoding="utf-8")
    (home / ".lima" / "other" / "sock").mkdir(parents=True)
    other_lima = home / ".lima" / "other" / "sock" / "docker.sock"
    other_lima.write_text("", encoding="utf-8")
    custom = tmp_path / "engine.sock"
    custom.write_text("", encoding="utf-8")
    client = tmp_path / "client.json"
    client.write_text("{}\n", encoding="utf-8")
    vault = tmp_path / "vault-token"
    vault.write_text("token\n", encoding="utf-8")
    request = pc.ConfinementRequest(
        mode=pc.ConfinementMode.ENFORCED, runtime_root=runtime, work_dir=work, home=home,
        database_url="postgresql://postgres@127.0.0.1:59991/app", ops_path=ops, prompt_file=prompt,
        role="worker", auth="claude-api-key", xdg_config_home=xdg, client_file=client,
        vault_token_file=vault, docker_host=f"unix://{custom}")
    profile = pc.seatbelt_profile(request)
    rendered = pc.render_bwrap(pc._rules(request))
    required = (
        os.path.realpath(real_aws), str(link),
        str(xdg / "looper"), str(xdg / "obs-cli"),
        str(Path(os.path.realpath(home)) / ".config" / "looper"),
        str(Path(os.path.realpath(home)) / ".config" / "obs-cli"),
        str(client), str(vault), os.path.realpath(vault),
        str(home / ".colima" / "default" / "docker.sock"), str(other_colima),
        str(home / ".lima" / "default" / "sock" / "docker.sock"), str(other_lima),
        str(home / ".docker" / "run" / "docker.sock"),
        str(home / ".orbstack" / "run" / "docker.sock"),
        "/var/run/docker.sock", "/private/var/run/docker.sock", "/run/docker.sock",
        str(custom),
    )
    for path in required:
        assert path in profile, path
    assert ("--tmpfs", os.path.realpath(real_aws)) in list(zip(rendered, rendered[1:]))
    triples = list(zip(rendered, rendered[1:], rendered[2:]))
    assert ("--ro-bind", "/dev/null", os.path.realpath(real_aws)) not in triples
    assert ("--ro-bind", "/dev/null", str(custom)) in triples


def test_bwrap_masks_directories_as_directories_and_files_as_files(tmp_path):
    home, _runtime, _work, _ops, _token, _prompt = _tree(tmp_path)
    aws = home / ".aws"
    aws.mkdir()
    (aws / "credentials").write_text("secret\n", encoding="utf-8")
    sock = tmp_path / "docker.sock"
    sock.write_text("", encoding="utf-8")
    request = _request(tmp_path, docker_host=f"unix://{sock}")
    args = pc.render_bwrap(pc._rules(request))
    target = os.path.realpath(aws)
    assert ("--tmpfs", target) in list(zip(args, args[1:]))
    triples = list(zip(args, args[1:], args[2:]))
    assert ("--ro-bind", "/dev/null", target) not in triples
    assert ("--ro-bind", "/dev/null", os.path.realpath(sock)) in triples


def test_the_capability_probe_masks_a_directory(monkeypatch):
    captured: list[list[str]] = []
    directory_existed: list[bool] = []

    def capture(command, **_kwargs):
        command = [str(part) for part in command]
        captured.append(command)
        if "--tmpfs" in command:
            directory_existed.append(os.path.isdir(command[command.index("--tmpfs") + 1]))
        return subprocess.CompletedProcess(command, 1)

    monkeypatch.setattr(pc.subprocess, "run", capture)
    assert pc._run_preflight("linux-bwrap-fs", "/usr/bin/bwrap") is False
    command = captured[0]
    assert "--tmpfs" in command
    directory = command[command.index("--tmpfs") + 1]
    assert directory_existed == [True]
    triples = list(zip(command, command[1:], command[2:]))
    assert ("--ro-bind", "/dev/null", directory) not in triples


@pytest.mark.parametrize("dsn,ports,socket_marks", [
    ("postgresql://db.example,db-b.example/app?port=5432,5433", (5432, 5433), ()),
    ("postgresql://db.example,,backup.example/app?port=5491,5492,5493", (5491, 5492, 5493), (5492,)),
    ("postgresql://%2Fvar%2Frun%2Fpostgresql/app", (5432,), ("/var/run/postgresql/.s.PGSQL.5432",)),
    ("host=db.example,,/tmp port=5491,5492,5493", (5491, 5492, 5493), ("/tmp/.s.PGSQL.5493",)),
    ("postgresql:///app?host=/tmp&port=5494", (5494,), ("/tmp/.s.PGSQL.5494",)),
    ("postgresql://[::1]:5495,db.example:5496/app", (5495, 5496), (5495,)),
    # libpq stores host and port separately, then applies each query key on its own.
    ("postgresql://app@db.example:59991/app?host=/tmp/sock", (59991,), ("/tmp/sock/.s.PGSQL.59991",)),
    ("postgresql://app@db.example/app?port=6000", (6000,), ()),
    ("postgresql://app@db.example:59991/app?host=10.9.8.7", (59991,), ()),
])
def test_database_endpoints_follow_client_list_semantics(dsn, ports, socket_marks):
    found_ports, sockets = pc.parse_database_endpoints(dsn)
    assert found_ports == ports
    if not socket_marks:
        assert sockets == ()
    for mark in socket_marks:
        if isinstance(mark, int):
            assert any(path.endswith(f"/.s.PGSQL.{mark}") for path in sockets), sockets
        else:
            directory = os.path.realpath(os.path.dirname(mark))
            name = os.path.basename(mark)
            assert os.path.join(directory, name) in sockets, sockets


def test_a_readable_procargs_probe_is_refused(tmp_path, monkeypatch):
    """The generated profile is refused if the child can inspect its parent's argv."""
    monkeypatch.setattr(pc.sys, "platform", "darwin")
    monkeypatch.setattr(pc.os, "access", lambda *_args, **_kwargs: True)
    _capture_probe(monkeypatch, _passing_probe_report(procargs_denied=False, procargs_status="open"))
    with pytest.raises(pc.ConfinementError) as raised:
        pc.prepare_launch(_request(tmp_path))
    assert raised.value.reason is pc.ConfinementReason.PREFLIGHT_FAILED


def test_ordinary_read_allows_stop_at_the_runtime_tree(tmp_path):
    """Read allows stop at the runtime root. Only a named per-run path may sit inside it."""
    home, runtime, _work, _ops, _token, _prompt = _tree(tmp_path)
    secret = runtime / "backups" / "dump.pg"
    secret.parent.mkdir(parents=True)
    secret.write_text("dump\n", encoding="utf-8")
    for allow in (runtime, runtime.parent, secret):
        refused = pc.plan_for(_request(tmp_path, read_dirs=(allow,)))
        assert refused.reason is pc.ConfinementReason.PATH_OVERLAP_REFUSED, allow
    per_run = runtime / "worktrees" / "proj"
    per_run.mkdir(parents=True)
    allowed = pc.plan_for(_request(
        tmp_path, work_dir=per_run, home=home, runtime_root=runtime))
    assert allowed.reason is not pc.ConfinementReason.PATH_OVERLAP_REFUSED
    dotted = per_run / ".." / "other"
    dotted.mkdir()
    crossed = pc.plan_for(_request(
        tmp_path, work_dir=per_run / ".." / "other", home=home, runtime_root=runtime))
    assert crossed.reason is pc.ConfinementReason.PATH_OVERLAP_REFUSED
    escape = per_run / "escape"
    escape.symlink_to(secret.parent)
    leaked = pc.plan_for(_request(
        tmp_path, work_dir=per_run, home=home, runtime_root=runtime))
    assert leaked.reason is pc.ConfinementReason.PATH_OVERLAP_REFUSED


@pytest.mark.parametrize("relative,kind,allowed", [
    ("worktrees/proj", "work_dir", True),
    ("worktrees", "work_dir", False),
    ("task-worktrees/job", "work_dir", True),
    (".local/consults/job", "work_dir", True),
    (".local/explorers/job", "work_dir", True),
    (".local/verification/job", "work_dir", True),
    (".local/prompts/hash.md", "prompt_file", True),
    (".local/prompts", "prompt_file", False),
    # The Claude settings directory matches the prompt file's parent and basename, but it is a directory.
    (".local/prompts/claude-settings", "prompt_file", False),
    (".local/prompts/claude-settings/hash.json", "claude_settings_file", True),
    (".local/prompts/claude-settings", "claude_settings_file", False),
    (".local/mcp/hash.json", "mcp_config", True),
    (".local/mcp", "mcp_config", False),
    (".local/codex/runs/hash", "runtime_home", True),
    (".local/codex/runs", "runtime_home", False),
    (".local/grok/run-sessions/task/run", "runtime_home", True),
    (".local/grok/run-sessions/task", "runtime_home", False),
    (".local/coco/shell-home", "runtime_home", True),
    (".local/cursor/shell-home", "runtime_home", True),
    (".local/codex", "runtime_home", False),
    ("runners/dsh-1/sessions/key/home", "runtime_home", True),
    ("runners/dsh-1/sessions/key", "runtime_home", False),
    ("runners/state", "runtime_home", False),
    ("dsh-sdk/sessions/abc", "runtime_home", True),
    ("dsh-sdk/sessions/abc/home", "runtime_home", True),
    ("dsh-sdk/sessions", "runtime_home", False),
    ("dsh-sdk", "runtime_home", False),
    (".local/dsh-sdk/sessions/abc", "runtime_home", False),
])
def test_per_run_grants_match_the_named_shapes(tmp_path, relative, kind, allowed):
    """A per-run grant is one named shape. The parent of those shapes stays inside the deny tree."""
    home, runtime, _work, _ops, _token, _prompt = _tree(tmp_path)
    path = runtime.joinpath(*relative.split("/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix:
        path.write_text("x\n", encoding="utf-8")
    else:
        path.mkdir(parents=True, exist_ok=True)
    plan = pc.plan_for(_request(tmp_path, home=home, runtime_root=runtime, **{kind: path}))
    if allowed:
        assert plan.reason is not pc.ConfinementReason.PATH_OVERLAP_REFUSED, relative
    else:
        assert plan.reason is pc.ConfinementReason.PATH_OVERLAP_REFUSED, relative


@pytest.mark.parametrize("auth,relative,directory", [
    ("claude-subscription", ".claude", True),
    ("claude-api-key", ".claude.json", False),
    ("claude-subscription", "Library/Keychains", True),
    ("agy-login", ".gemini/antigravity", True),
    ("agy-login", ".gemini/antigravity-cli/antigravity-oauth-token", False),
], ids=["auth-dir", "login-file", "keychain", "agy-dir", "agy-oauth-token"])
def test_builtin_read_exceptions_stop_at_the_runtime_tree(tmp_path, auth, relative, directory):
    """A built-in auth directory, login file, or Keychain exception that resolves inside the runtime root is refused."""
    home, runtime, work, ops, _token, prompt = _tree(tmp_path)
    if directory:
        target = runtime / "other-run" / "grant"
        target.mkdir(parents=True)
        (target / "state").write_text("secret\n", encoding="utf-8")
    else:
        target = runtime / "other-run" / "login.json"
        target.parent.mkdir(parents=True)
        target.write_text("{}\n", encoding="utf-8")
    link = home.joinpath(*relative.split("/"))
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target, target_is_directory=directory)
    refused = pc.plan_for(_request(
        tmp_path, home=home, runtime_root=runtime, work_dir=work, ops_path=ops, prompt_file=prompt, auth=auth))
    assert refused.reason is pc.ConfinementReason.PATH_OVERLAP_REFUSED, relative
    with pytest.raises(pc.ConfinementError):
        pc.seatbelt_profile(_request(
            tmp_path, home=home, runtime_root=runtime, work_dir=work, ops_path=ops, prompt_file=prompt, auth=auth))


def test_a_builtin_auth_directory_outside_the_runtime_root_stays_allowed(tmp_path):
    """The same built-in directory is still granted when its resolved path stays outside the runtime root."""
    home, runtime, work, ops, _token, prompt = _tree(tmp_path)
    claude = home / ".claude"
    claude.mkdir()
    (claude / "settings.json").write_text("{}\n", encoding="utf-8")
    request = _request(
        tmp_path, home=home, runtime_root=runtime, work_dir=work, ops_path=ops, prompt_file=prompt,
        auth="claude-subscription")
    profile = pc.seatbelt_profile(request)
    resolved = os.path.realpath(claude)
    assert not resolved.startswith(os.path.realpath(runtime) + os.sep)
    assert f"(allow file-read* (subpath {json.dumps(resolved)}))" in profile


def test_agy_login_confinement_allows_only_oauth_token_file_inside_gemini(tmp_path):
    """Agy login opens only the literal antigravity-oauth-token file under ~/.gemini on both Seatbelt and bwrap."""
    home, runtime, work, ops, _token, prompt = _tree(tmp_path)
    gemini = home / ".gemini"
    cli_dir = gemini / "antigravity-cli"
    (gemini / "config").mkdir(parents=True)
    (gemini / "config" / "mcp_config.json").write_text('{"mcpServers":{"obs":{}}}\n', encoding="utf-8")
    (cli_dir / "conversations").mkdir(parents=True)
    (cli_dir / "conversations" / "chat.pb").write_text("private", encoding="utf-8")
    (cli_dir / "settings.json").write_text('{"model":"x"}\n', encoding="utf-8")
    (cli_dir / "loop").symlink_to(gemini, target_is_directory=True)
    oauth_token = cli_dir / "antigravity-oauth-token"
    oauth_token.write_text('{"token":"synthetic"}\n', encoding="utf-8")

    request = _request(
        tmp_path, home=home, runtime_root=runtime, work_dir=work, ops_path=ops, prompt_file=prompt,
        auth="agy-login",
    )
    profile = pc.seatbelt_profile(request)
    real_gemini = os.path.realpath(gemini)
    real_token = os.path.realpath(oauth_token)
    assert f"(deny file-read* (subpath {json.dumps(real_gemini)}))" in profile
    assert f"(allow file-read* (literal {json.dumps(real_token)}))" in profile
    assert f"(allow file-read* (subpath {json.dumps(os.path.realpath(cli_dir))}))" not in profile

    rules = pc._rules(request)
    bwrap = list(pc.render_bwrap(rules))
    assert ["--tmpfs", os.path.realpath(gemini / "config")] in [bwrap[i:i + 2] for i in range(len(bwrap) - 1)]
    assert ["--tmpfs", os.path.realpath(cli_dir / "conversations")] in [bwrap[i:i + 2] for i in range(len(bwrap) - 1)]
    assert ["--ro-bind", "/dev/null", os.path.realpath(cli_dir / "settings.json")] in [
        bwrap[i:i + 3] for i in range(len(bwrap) - 2)
    ]
    assert ["--ro-bind", "/dev/null", real_token] not in [bwrap[i:i + 3] for i in range(len(bwrap) - 2)]
    assert ["--ro-bind", real_token, real_token] in [bwrap[i:i + 3] for i in range(len(bwrap) - 2)]
    assert os.path.realpath(cli_dir) not in [bwrap[i + 1] for i in range(len(bwrap) - 1) if bwrap[i] == "--tmpfs"]


@pytest.mark.parametrize("relative,field", [
    (".local/prompts/hash.md", "prompt_file"),
    (".local/prompts/claude-settings/hash.json", "claude_settings_file"),
    (".local/mcp/hash.json", "mcp_config"),
])
def test_a_directory_is_not_a_single_file_grant(tmp_path, relative, field):
    """A named single-file field refuses a directory, including one whose name looks like a file."""
    home, runtime, _work, _ops, _token, _prompt = _tree(tmp_path)
    path = runtime.joinpath(*relative.split("/"))
    path.mkdir(parents=True)
    (path / "child").write_text("x\n", encoding="utf-8")
    refused = pc.plan_for(_request(tmp_path, home=home, runtime_root=runtime, **{field: path}))
    assert refused.reason is pc.ConfinementReason.PATH_OVERLAP_REFUSED, relative
    with pytest.raises(pc.ConfinementError):
        pc.seatbelt_profile(_request(tmp_path, home=home, runtime_root=runtime, **{field: path}))


def test_a_symlink_to_a_directory_is_not_a_single_file_grant(tmp_path):
    """The file check follows the resolved path, so a symlink to a directory is refused."""
    home, runtime, _work, _ops, _token, _prompt = _tree(tmp_path)
    directory = runtime / ".local" / "prompts" / "claude-settings"
    directory.mkdir(parents=True)
    link = runtime / ".local" / "prompts" / "hash.md"
    link.symlink_to(directory, target_is_directory=True)
    refused = pc.plan_for(_request(tmp_path, home=home, runtime_root=runtime, prompt_file=link))
    assert refused.reason is pc.ConfinementReason.PATH_OVERLAP_REFUSED


_NAMED_FILE_GRANTS = (
    (".local/prompts/hash.md", "prompt_file"),
    (".local/prompts/claude-settings/hash.json", "claude_settings_file"),
    (".local/mcp/hash.json", "mcp_config"),
)


@pytest.mark.parametrize("relative,field", _NAMED_FILE_GRANTS)
def test_an_unclassifiable_single_file_grant_is_refused(tmp_path, relative, field):
    """A named file whose type cannot be read is refused.

    The parent directory is mode 000, so classifying the existing target raises
    PermissionError. This uses a real unreadable parent, not a monkeypatch.
    """
    home, runtime, _work, _ops, _token, _prompt = _tree(tmp_path)
    path = runtime.joinpath(*relative.split("/"))
    path.parent.mkdir(parents=True)
    path.write_text("x\n", encoding="utf-8")
    path.parent.chmod(0)
    try:
        refused = pc.plan_for(_request(tmp_path, home=home, runtime_root=runtime, **{field: path}))
        assert refused.reason is pc.ConfinementReason.PATH_OVERLAP_REFUSED, refused.detail
        assert refused.detail == "a single-file grant cannot be classified"
        with pytest.raises(pc.ConfinementError) as profile_error:
            pc.seatbelt_profile(_request(tmp_path, home=home, runtime_root=runtime, **{field: path}))
        with pytest.raises(pc.ConfinementError) as launch_error:
            pc.prepare_launch(_request(tmp_path, home=home, runtime_root=runtime, **{field: path}))
    finally:
        path.parent.chmod(0o755)
    assert profile_error.value.reason is pc.ConfinementReason.PATH_OVERLAP_REFUSED
    assert str(profile_error.value) == "a single-file grant cannot be classified"
    assert launch_error.value.reason is pc.ConfinementReason.PATH_OVERLAP_REFUSED
    assert str(launch_error.value) == "a single-file grant cannot be classified"


@pytest.mark.parametrize("relative,field", _NAMED_FILE_GRANTS)
def test_a_missing_single_file_grant_is_not_a_classification_failure(tmp_path, relative, field):
    """A named file that is not there yet is not a classification failure."""
    home, runtime, _work, _ops, _token, _prompt = _tree(tmp_path)
    path = runtime.joinpath(*relative.split("/"))
    path.parent.mkdir(parents=True)
    assert not path.exists()
    plan = pc.plan_for(_request(tmp_path, home=home, runtime_root=runtime, **{field: path}))
    assert plan.reason is not pc.ConfinementReason.PATH_OVERLAP_REFUSED, plan.detail
    assert plan.detail != "a single-file grant cannot be classified"
    assert plan.detail != "a single-file grant is a directory"


@pytest.mark.parametrize("field", [
    "read_dirs", "work_dir", "prompt_file", "claude_settings_file", "mcp_config", "runtime_home",
    "login_file",
])
def test_a_file_inside_the_runtime_root_is_refused_on_every_read_allow(tmp_path, field):
    """Every read-allow field refuses a file inside the runtime root that is not a per-run grant."""
    _home, runtime, _work, _ops, _token, _prompt = _tree(tmp_path)
    secret = runtime / "backups" / "dump.pg"
    secret.parent.mkdir(parents=True)
    secret.write_text("dump\n", encoding="utf-8")
    value = (secret,) if field == "read_dirs" else secret
    refused = pc.plan_for(_request(tmp_path, **{field: value}))
    assert refused.reason is pc.ConfinementReason.PATH_OVERLAP_REFUSED


def test_procargs_probe_accepts_only_a_permission_denial(tmp_path, monkeypatch):
    """EPERM or EACCES is a denial. Another errno or an exception fails the probe."""
    monkeypatch.setattr(pc.sys, "platform", "darwin")
    monkeypatch.setattr(pc.os, "access", lambda *_args, **_kwargs: True)

    def launch(status):
        _capture_probe(monkeypatch, _passing_probe_report(procargs_status=status))
        return pc.prepare_launch(_request(tmp_path))

    assert launch("denied").applied
    for status in ("open", "failed"):
        with pytest.raises(pc.ConfinementError) as raised:
            launch(status)
        assert raised.value.reason is pc.ConfinementReason.PREFLIGHT_FAILED
    assert pc.procargs_observation(1, errno.EPERM, False) == "denied"
    assert pc.procargs_observation(1, errno.EACCES, False) == "denied"
    assert pc.procargs_observation(1, errno.ESRCH, False) == "failed"
    assert pc.procargs_observation(1, errno.EINVAL, False) == "failed"
    assert pc.procargs_observation(0, 0, False) == "open"
    assert pc.procargs_observation(None, None, True) == "failed"
    assert "procargs_observation(" in pc._GENERATED_POLICY_PROBE
    assert "read_kern_procargs2(" in pc._GENERATED_POLICY_PROBE
    assert "procargs_denied = True" not in pc._GENERATED_POLICY_PROBE
    assert "procargs_denied = rc != 0" not in pc._GENERATED_POLICY_PROBE


@pytest.mark.darwin_kernel
def test_confined_profile_denies_procargs(tmp_path):
    """The same query succeeds on the host and is denied inside the generated profile."""
    if sys.platform != "darwin":
        pytest.skip("process-identity Seatbelt evidence runs on macOS only")
    if not _sandbox_applies():
        pytest.skip("sandbox-exec cannot apply a profile in this process; nested Seatbelt is refused")
    # The same KERN_PROCARGS2 query, outside confinement, must succeed for this process.
    # The confined child asks about its parent, which is this process.
    rc, err = pc.read_kern_procargs2(os.getpid())
    assert (rc, err) == (0, 0), (rc, err)
    plan = pc.prepare_launch(_request(tmp_path))
    assert plan.applied
    script = tmp_path / "procargs.py"
    script.write_text(
        "import os\n"
        "from looper.agents.process_confinement import procargs_observation, read_kern_procargs2\n"
        "parent = os.getppid()\n"
        "rc, err = read_kern_procargs2(parent)\n"
        "status = procargs_observation(rc, err, False)\n"
        "print('procargs', status)\n"
        "print('errno', err)\n",
        encoding="utf-8")
    done = subprocess.run(pc.wrap([sys.executable, str(script)], plan), capture_output=True, timeout=20,
                          check=False, text=True)
    assert done.returncode == 0, done.stderr
    assert "procargs denied" in done.stdout
    assert f"errno {errno.EPERM}" in done.stdout or f"errno {errno.EACCES}" in done.stdout


def test_enforced_unavailable_host_is_on_the_startup_snapshot(monkeypatch):
    """The server start-up snapshot carries process confinement when enforced mode cannot be applied."""
    import asyncio
    from unittest.mock import AsyncMock

    from looper.agents import serve

    async def run():
        ok = serve.self_check.Check("test", "Test", "ok", "ready")
        for name in ("claude_check", "codex_login_check", "grok_login_check", "cursor_login_check",
                     "ttadk_check", "llmrec_check", "gateway_check", "provider_limit_checks"):
            monkeypatch.setattr(serve.self_check, name, AsyncMock(return_value=ok))
        for name in ("check_lark_cli", "check_git", "check_projects_root"):
            monkeypatch.setattr(serve.self_check, name, lambda *_args, **_kwargs: ok)
        _patch_settings(monkeypatch, {pc.MODE_KEY: "enforced"})
        monkeypatch.setattr(pc, "host_status", lambda **_kwargs: {
            "platform": "darwin", "mechanism": "macos-seatbelt", "self_check": "fail",
            "detail": "the host cannot enforce process confinement"})
        snapshot: list[dict[str, str]] = []
        database = serve.self_check.Check("database", "Database", "ok", "ready")
        await serve._advisory_startup_checks(snapshot, database, claude_bin="unused", lark_enabled=False,
                                            projects_root="")
        found = [item for item in snapshot if item["id"] == "process_confinement"]
        assert len(found) == 1
        assert found[0]["status"] == "fail"
        assert found[0]["detail"] == "the host cannot enforce process confinement"

    asyncio.run(run())
