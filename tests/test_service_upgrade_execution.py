"""Planned deployments exercise CLI ordering, failure recovery and their reports."""
from __future__ import annotations

import json
import io
import asyncio
import ensurepip
import hashlib
import multiprocessing
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import tarfile
import urllib.error
import venv
import zipfile
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper import cli, components
from looper.agents import operator_auth, service
from looper.upgrade import UpgradeKind, UpgradePlan

_REAL_INSTALLER = service._install_target
_REAL_DEPENDENCY_PREPARATION = service._prepare_checkout_dependencies
_REAL_UNIT_PACKAGE_ROOT = service._unit_package_root


def shell_environment():
    return {name: value for name, value in os.environ.items()
            if name not in (*service._PYTHON_IMPORT_OVERRIDES, *service._GIT_REPOSITORY_OVERRIDES)}


def wheel_paths(host):
    return json.dumps([str(host.cwd / ".venv"), str(host.package_root), str(host.package_root)])


def manifest(change=None, version="1.0.0"):
    return components.Manifest(version, "startup", {
        name: ("b" if name == change else "a") * 64 for name in ("web", "control_plane", "keeper", "runners")},
        {"run_manifest_version": 0, "work_contract": "c" * 64, "review_contract": "d" * 64,
         "seat_tools": {"worker": "e" * 64, "reviewer": "f" * 64}, "keeper_protocols": []},
        {"web": "f" * 64})


@pytest.fixture
def system_responses(monkeypatch):
    from looper.agents.drain import DrainState
    from looper.agents.http_server import AgentHTTPServer
    from looper.agents.v1_domains import status
    from looper.db import tasks

    monkeypatch.setattr(tasks, "status_counts", AsyncMock(return_value=[]))
    server = SimpleNamespace(
        _supervisor=SimpleNamespace(agent_status=lambda: {}),
        _web_adapter=SimpleNamespace(healthcheck=lambda: {
            "channel": "web", "healthy": True, "active_sse_streams": 0}),
        _drain=DrainState(), _checks_now=AsyncMock(return_value=[]),
        _has_session=AsyncMock(return_value=False), _managers=None, _manager_ops=None,
        _started_at=datetime.now(timezone.utc), _scheduler=None, _worker_pool=None)
    # Use the handlers' result shapes: only health identifies the serving process.
    dashboard = asyncio.run(AgentHTTPServer._status_result(server, {}))
    health = asyncio.run(status.run(server, SimpleNamespace(operation_id="system.health"), {}, None, {}))
    return SimpleNamespace(status=dashboard, health=lambda pid: {**health, "pid": pid})


@pytest.fixture(autouse=True)
def _no_target_ops_check(monkeypatch):
    # These fake hosts cannot export a target's sources; the check is covered by test_service_upgrade_ops_check.py.
    monkeypatch.setattr(service, "_check_target_ops_file", lambda *args, **kwargs: None)


@pytest.fixture
def deployment(tmp_path, monkeypatch, system_responses):
    root = tmp_path / "runtime"
    operator_auth.ensure_token(root)
    unit = tmp_path / "unit"
    unit.write_text("isolated manager")
    events = []
    current = manifest()
    target = manifest("control_plane", "1.0.1")
    state = service.State(installed=True, loaded=True, running=True, pid=123456789)
    elapsed = [0.0]
    sleeps = []
    clock_reads = 0

    def clock():
        nonlocal clock_reads
        clock_reads += 1
        assert clock_reads < 20000, "upgrade stopped advancing its polling loop"
        return elapsed[0]

    def sleep(seconds):
        assert seconds > 0
        sleeps.append(seconds)
        assert len(sleeps) < 4000, "upgrade exceeded its test polling budget"
        elapsed[0] += seconds
        assert elapsed[0] <= 1800, "upgrade exceeded its test deadline"

    statuses = [{"phase": "draining", "waiting": {"runs": []}}, {"phase": "drained"}]
    scenario = SimpleNamespace(target=target, current=current, install_error=False, stop_error=False, stop_then_error=False,
                               verify_error=False, process_lingers=False, prepare_error=False,
                               prepared=[])

    def operation(port, token, name, args, **kwargs):
        events.append(name)
        if name == "health":
            if not state.running:
                raise service.ServiceError("health unavailable")
            return system_responses.health(state.pid)
        if name == "drain_cancel":
            return {"phase": "serving"}
        return statuses.pop(0) if len(statuses) > 1 else statuses[0]

    def stop():
        events.append("stop")
        if scenario.stop_error:
            raise service.ServiceError("stop failed")
        state.running = False
        state.pid = None
        if scenario.stop_then_error:
            scenario.stop_then_error = False
            raise service.ServiceError("manager stopped the service but lost its response")

    def start():
        events.append("start")
        state.running = True
        state.pid = 123456790

    def install(*args, **kwargs):
        assert not state.running, "install must wait for the old control plane to exit"
        assert "stop" in events
        assert "drained" in [status.get("phase") for status in statuses] or statuses[0].get("deadline_passed")
        events.append("install")
        if scenario.install_error:
            raise service.ServiceError("install failed")
        scenario.current = scenario.target

    def run(argv, **kwargs):
        if argv[:3] == [host.executable, "-I", "-c"]:
            output = wheel_paths(host) if "sysconfig" in argv[-1] else str(tmp_path / ".venv")
            return subprocess.CompletedProcess(argv, 0, output, "")
        assert argv[:3] == ["git", "-C", str(tmp_path)]
        return subprocess.CompletedProcess(argv, 0, "1" * 40 if "rev-parse" in argv else "", "")

    host = service.Host(system="Linux", home=tmp_path / "home", uid=1, environ={},
        executable="python", cwd=tmp_path, package_root=tmp_path, run=run, clock=clock, sleep=sleep,
        get_components=lambda port, token, **kwargs: (current if scenario.verify_error else scenario.current).to_dict(),
        system_operation=operation, get_status=lambda *args, **kwargs: system_responses.status,
        get_whoami=lambda *args, **kwargs: {"looper_version": scenario.current.version},
        port_in_use=lambda port, address="127.0.0.1": False, pid_alive=lambda pid: scenario.process_lingers)
    manager = SimpleNamespace(host=host, state=lambda: state, unit_path=unit,
        ops=lambda: None,
        unit_argv=lambda: service.looper_command(host.executable) + ["serve"],
        unit_settings=lambda **kwargs: (18841, root / "logs/serve.log", root), start=start, stop=stop)
    monkeypatch.setattr(service, "manager", lambda *args: manager)
    monkeypatch.setattr(service.Host, "current", classmethod(lambda cls: host))
    monkeypatch.setattr(components, "manifest_from_git", lambda *args: scenario.target)
    monkeypatch.setattr(components, "loaded_manifest", lambda: current)
    monkeypatch.setattr(service, "_install_target", install)

    def prepare_dependencies(host, source, environment=None):
        assert state.running, "the target's dependencies are prepared while the old version serves"
        assert "drain" not in events
        scenario.prepared.append(source)
        if scenario.prepare_error:
            raise service.ServiceError("preparing dependencies failed")

    monkeypatch.setattr(service, "_prepare_checkout_dependencies", prepare_dependencies)
    monkeypatch.setattr(service, "_unit_package_root", lambda host, mgr: host.package_root.resolve())
    monkeypatch.setattr(service, "__file__", str(tmp_path / "looper/agents/service.py"))
    return SimpleNamespace(host=host, events=events, statuses=statuses, state=state, scenario=scenario,
                           root=root, elapsed=elapsed, sleeps=sleeps, responses=system_responses)


def report(deployment):
    return json.loads((deployment.root / "logs/serve.log").read_text().splitlines()[-1])


@pytest.mark.parametrize("mode", ["restart", "upgrade", "recovery", "conflict", "web"])
def test_service_deployment_uses_configured_ipv6_host(deployment, monkeypatch, capsys, mode):
    case = deployment
    mgr = service.manager(case.host, "test")
    # An exposed server: it has a password, or the service commands would refuse before this.
    operator_auth.set_password(case.root, "admin", "a long private password")
    mgr.ops = lambda: SimpleNamespace(host="::", path=None, public_url="", runtime_root=case.root)
    operation = case.host.system_operation
    requests, connections = [], []

    def open_request(request, *, timeout):
        assert request.host == "[::1]:18841"
        path = request.selector
        requests.append(path)
        if path == "/api/v1/system/components":
            result = case.scenario.current.to_dict()
        elif path == "/api/v1/system/status":
            result = case.responses.status
        elif path == "/api/v1/whoami":
            result = {"looper_version": case.scenario.current.version}
        elif path == "/index.html":
            return io.BytesIO(b"dashboard")
        else:
            result = operation(18841, "token", path.rsplit("/", 1)[-1], json.loads(request.data))
        return io.BytesIO(json.dumps({"status": "ok", "result": result}).encode())

    def port_in_use(port, address="127.0.0.1"):
        connections.append(address)
        assert address == "::1"
        return mode == "conflict"

    monkeypatch.setattr(service.urllib.request, "build_opener", lambda *args: SimpleNamespace(open=open_request))
    case.host.get_status = service._get_status
    case.host.get_components = service._get_components
    case.host.system_operation = service._system_operation
    case.host.get_whoami = service._get_whoami
    case.host.get_index = service._get_index
    case.host.port_in_use = port_in_use
    case.scenario.install_error = mode in ("recovery", "conflict")
    if mode == "web":
        case.scenario.target = manifest("web", "1.0.1")

        def install(*args, **kwargs):
            case.scenario.current = case.scenario.target
            return b"dashboard", "f" * 64

        monkeypatch.setattr(service, "_install_target", install)
        monkeypatch.setattr(service, "_prepare_checkout_dashboard", lambda *args: nullcontext())
    command = ["restart", "--drain"] if mode == "restart" else ["upgrade"]
    assert cli.main(["service", *command, "--timeout", "2"]) == int(mode in ("recovery", "conflict"))
    data = report(case)
    assert requests and "/api/v1/system/components" in requests
    if mode in ("recovery", "conflict"):
        assert data["serving"] and "/api/v1/system/status" in requests
        assert "/api/v1/system/drain_cancel" in requests
        assert data["status"] == "failed"
        if mode == "conflict":
            assert "another process" in data["recovery_error"]
            assert "/api/v1/system/health" in requests
        else:
            assert "recovery_error" not in data
    else:
        assert data["status"] == "ok" and "/api/v1/whoami" in requests
    if mode == "web":
        assert "/index.html" in requests and "stop" not in case.events
    else:
        assert "/api/v1/system/drain" in requests and "/api/v1/system/drain_status" in requests
        assert connections


@pytest.mark.parametrize("kind", [UpgradeKind.CONTROL_PLANE, UpgradeKind.FULL])
def test_slow_start_with_advancing_log_succeeds_with_default_timeout(deployment, monkeypatch, kind):
    import looper.upgrade

    monkeypatch.setattr(looper.upgrade, "decide", lambda *args, **kwargs: UpgradePlan(kind, (), ("control_plane",)))
    log = deployment.root / "logs/serve.log"
    log.parent.mkdir(parents=True)
    started = []

    def status(*args, **kwargs):
        if "start" not in deployment.events:
            return deployment.responses.status
        if not started:
            started.append(deployment.elapsed[0])
        with log.open("a") as output:
            output.write(f"startup progress {deployment.elapsed[0]}\n")
        if deployment.elapsed[0] - started[0] >= 200:
            return {**deployment.responses.status, "keepers": {"pending": 0}}
        return None

    deployment.host.get_status = status
    assert cli.main(["service", "upgrade"]) == 0
    assert deployment.elapsed[0] - started[0] == 200
    assert deployment.events.count("start") == 1
    assert deployment.events.count("stop") == 1
    assert report(deployment)["serving"] is True


@pytest.mark.parametrize("flags, deadline", [([], 300), (["--start-timeout", "0.5"], 0.5), (["--timeout", "4"], 4)])
@pytest.mark.parametrize("progress", [True, False])
def test_live_start_timeout_reports_starting_without_restarting(deployment, capsys, flags, deadline, progress):
    log = deployment.root / "logs/serve.log"
    log.parent.mkdir(parents=True)
    log.write_text("startup step: old_step\n")
    started = []

    def status(*args, **kwargs):
        if "start" not in deployment.events:
            return deployment.responses.status
        if not started:
            started.append(deployment.elapsed[0])
        if progress:
            with log.open("a") as output:
                output.write("INFO looper.agents.serve: startup step: kept_scan\nworking\n")
        return None

    deployment.host.get_status = status
    assert cli.main(["service", "upgrade", *flags]) == 1
    assert deployment.elapsed[0] - started[0] == deadline
    assert deployment.state.running
    assert deployment.events.count("start") == 1
    assert deployment.events.count("stop") == 1
    assert "drain_cancel" not in deployment.events
    data = report(deployment)
    assert data["starting"] is True and data["serving"] is False
    assert data["status"] == "starting"
    assert data["last_startup_step"] == ("kept_scan" if progress else None)
    assert "restart_hint" not in data
    error = capsys.readouterr().err
    assert "still starting" in data["error"] and "do not restart" in error
    assert "starting: yes" in error
    assert "serving: no" not in error.splitlines()[0]


def test_recovery_start_timeout_also_leaves_live_process_starting(deployment, capsys):
    deployment.scenario.install_error = True
    deployment.host.get_status = lambda *args, **kwargs: (
        deployment.responses.status if "start" not in deployment.events else None)
    assert cli.main(["service", "upgrade", "--start-timeout", "2"]) == 1
    assert deployment.events.count("start") == 1 and deployment.state.running
    assert "drain_cancel" not in deployment.events
    data = report(deployment)
    assert data["starting"] is True and data["serving"] is False
    assert "still starting" in data["recovery_error"]
    assert "restart_hint" not in data
    assert "do not restart" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf"])
def test_invalid_start_timeout_refused_without_any_mutation(deployment, value):
    assert cli.main(["service", "upgrade", "--start-timeout", value]) == 1
    assert deployment.events == []


@pytest.mark.parametrize("startup_steps", [None, {"imports": 1.3, "pool": 0.1, "total": 2.6}])
def test_upgrade_report_copies_startup_steps_when_available(deployment, startup_steps):
    if startup_steps is not None:
        deployment.responses.status["startup_steps"] = startup_steps
    assert cli.main(["service", "upgrade"]) == 0
    data = report(deployment)
    assert data["status"] == "ok"
    assert isinstance(data["stop_seconds"], (int, float))
    assert isinstance(data["install_seconds"], (int, float))
    assert isinstance(data["relaunch_seconds"], (int, float))
    if startup_steps is None:
        assert "startup_steps" not in data
        assert data["startup_total"] is None
    else:
        assert data["startup_steps"] == startup_steps
        assert data["startup_total"] == 2.6


def test_upgrade_report_breaks_down_gap_seconds_into_phases(deployment, monkeypatch):
    # Advance clock across stop (1.5s), install (2.25s), and start/relaunch (4.0s with 2.5s startup_total).
    deployment.responses.status["startup_steps"] = {"imports": 1.0, "pool": 1.5, "total": 2.5}
    real_stop = service._stop_for_install
    real_start = service._start_and_wait

    def timed_stop(*args, **kwargs):
        deployment.elapsed[0] += 1.5
        return real_stop(*args, **kwargs)

    def timed_start(*args, **kwargs):
        deployment.elapsed[0] += 4.0
        return real_start(*args, **kwargs)

    def timed_installer():
        deployment.elapsed[0] += 2.25
        return None

    monkeypatch.setattr(service, "_stop_for_install", timed_stop)
    monkeypatch.setattr(service, "_start_and_wait", timed_start)
    mgr = service.manager(deployment.host, "test")
    plan = UpgradePlan(UpgradeKind.FULL, ("test breakdown",), ("control_plane",))
    service._execute_plan(
        deployment.host, mgr, port=18841, root=deployment.root,
        log_path=deployment.root / "logs/serve.log", plan=plan, running=manifest(), target=manifest(),
        installer=timed_installer, timeout=120, drain_timeout=10, no_force=False,
    )
    data = report(deployment)
    assert data["stop_seconds"] == 1.5
    assert data["install_seconds"] == 2.25
    assert data["startup_total"] == 2.5
    assert data["relaunch_seconds"] == 1.5
    assert data["gap_seconds"] == 7.75
    assert round(data["stop_seconds"] + data["install_seconds"] + data["relaunch_seconds"] + data["startup_total"], 3) == data["gap_seconds"]


@pytest.mark.parametrize("name,value", [
    ("PYTHONPATH", "other"), ("GIT_DIR", "other"),
    *((name, "") for name in service._GIT_REPOSITORY_OVERRIDES),
])
@pytest.mark.parametrize("dry_run", [False, True])
def test_upgrade_refuses_shell_import_or_repository_overrides_before_contacting_service(
        deployment, monkeypatch, name, value, dry_run, capsys):
    deployment.host.environ = {name: value}
    deployment.host.run = lambda *args, **kwargs: pytest.fail("must refuse before running git or Python")
    deployment.host.get_components = lambda *args, **kwargs: pytest.fail("must refuse first")
    monkeypatch.setattr(service, "manager", lambda *args: pytest.fail("must refuse before reading the unit"))
    assert cli.main(["service", "upgrade", *(["--dry-run"] if dry_run else [])]) == 1
    assert deployment.events == []
    assert name in capsys.readouterr().err


@pytest.mark.parametrize("name", service._PYTHON_IMPORT_OVERRIDES)
@pytest.mark.parametrize("dry_run", [False, True])
def test_upgrade_allows_empty_shell_python_import_overrides(deployment, name, dry_run, capsys):
    deployment.host.environ = {name: ""}
    assert cli.main(["service", "upgrade", *(["--dry-run"] if dry_run else [])]) == 0
    if dry_run:
        assert "FULL" in capsys.readouterr().out
        assert deployment.events == []
    else:
        assert report(deployment)["status"] == "ok"
        assert deployment.events[-3:] == ["stop", "install", "start"]


@pytest.mark.parametrize("wheel", [False, True])
@pytest.mark.parametrize("dry_run", [False, True])
def test_upgrade_refuses_code_from_another_package_root(
        deployment, tmp_path, monkeypatch, wheel, dry_run, capsys):
    deployment.host.package_root = tmp_path / "other-checkout"
    monkeypatch.setattr(service, "_unit_package_root", lambda *args: tmp_path.resolve())
    flags = (["--to", "target.whl"] if wheel else []) + (["--dry-run"] if dry_run else [])
    assert cli.main(["service", "upgrade", *flags]) == 1
    assert deployment.events == []
    error = capsys.readouterr().err
    assert str(deployment.host.package_root) in error and str(tmp_path.resolve()) in error


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("argv", [["/other/bin/looper", "serve"], []])
def test_upgrade_refuses_another_interpreter_before_contacting_service(deployment, dry_run, argv, capsys):
    service.manager(deployment.host, "test").unit_argv = lambda: argv
    deployment.host.get_components = lambda *args, **kwargs: pytest.fail("must refuse before contacting the service")
    assert cli.main(["service", "upgrade", *(["--dry-run"] if dry_run else [])]) == 1
    assert deployment.events == []
    assert "run looper service upgrade with that looper" in capsys.readouterr().err


@pytest.mark.parametrize("dry_run", [False, True])
def test_upgrade_refuses_unreadable_unit(deployment, dry_run, capsys):
    def unreadable():
        raise OSError("cannot read unit")
    service.manager(deployment.host, "test").unit_argv = unreadable
    assert cli.main(["service", "upgrade", *(["--dry-run"] if dry_run else [])]) == 1
    assert deployment.events == []
    assert "cannot read the service unit" in capsys.readouterr().err


@pytest.mark.parametrize("system", ["Linux", "Darwin"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_checkout_upgrade_refuses_unit_pythonpath_before_drain(
        deployment, tmp_path, monkeypatch, system, dry_run, capsys):
    environment = tmp_path / ".venv"
    venv.EnvBuilder().create(environment)
    python = str(environment / "bin/python")
    foreign = tmp_path / "foreign"
    for checkout in (tmp_path, foreign):
        (checkout / "looper").mkdir(parents=True, exist_ok=True)
        (checkout / "looper/__init__.py").write_text("")

    def execute(argv, *, env=None):
        return subprocess.run(argv, cwd=environment / "bin", env=env,
                              capture_output=True, text=True, timeout=10)

    site = Path(execute([python, "-I", "-c",
        "import sysconfig; print(sysconfig.get_path('purelib'))"]).stdout.strip())
    (site / "checkout.pth").write_text(str(tmp_path) + "\n")
    entry = environment / "bin/looper"
    entry.write_text(f"#!{python}\nimport looper; print(looper.__file__)\n")
    entry.chmod(0o755)
    unit_env = {"PYTHONPATH": str(foreign)}
    # The unit's own executable really imports the foreign checkout, while -I sees this one.
    loaded = execute([str(entry)], env=unit_env)
    assert loaded.returncode == 0, loaded.stderr
    assert Path(loaded.stdout.strip()) == foreign / "looper/__init__.py"
    isolated = execute([python, "-I", "-c", "import looper; print(looper.__file__)"])
    assert Path(isolated.stdout.strip()) == tmp_path / "looper/__init__.py"
    deployment.host.system, deployment.host.executable = system, python
    mgr = service.manager(deployment.host, "test")
    if system == "Darwin":
        mgr.unit_path.write_bytes(plistlib.dumps({"EnvironmentVariables": unit_env}))
    else:
        mgr.unit_path.write_text(f'Environment="PYTHONPATH={foreign}"\n')
    monkeypatch.setattr(service, "_unit_package_root", _REAL_UNIT_PACKAGE_ROOT)
    run = deployment.host.run
    deployment.host.run = lambda argv, **kwargs: execute(argv, **kwargs) if argv[0] == python else run(argv)
    assert cli.main(["service", "upgrade", *(["--dry-run"] if dry_run else [])]) == 1
    assert deployment.events == []
    assert deployment.state.running
    assert "PYTHONPATH" in capsys.readouterr().err


@pytest.mark.parametrize("dry_run", [False, True])
def test_wheel_upgrade_refuses_package_outside_install_scheme_before_drain(
        deployment, tmp_path, monkeypatch, dry_run, capsys):
    environment = tmp_path / ".venv"
    venv.EnvBuilder().create(environment)
    deployment.host.executable = str(environment / "bin/python")
    deployment.host.run = lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=10)
    monkeypatch.setattr(components, "manifest_from_wheel", lambda *args: deployment.scenario.target)
    assert cli.main(["service", "upgrade", "--to", str(tmp_path / "update.whl"),
                     *(["--dry-run"] if dry_run else [])]) == 1
    assert deployment.events == []
    assert deployment.state.running
    assert "outside the interpreter's installation paths" in capsys.readouterr().err


@pytest.mark.parametrize("dry_run", [False, True])
def test_checkout_upgrade_refuses_foreign_sync_environment_before_drain(
        deployment, tmp_path, monkeypatch, dry_run, capsys):
    environment = tmp_path / ".venv"
    venv.EnvBuilder().create(environment)
    deployment.host.executable = str(environment / "bin/python")
    foreign = tmp_path / "other-venv"
    deployment.host.environ = {**shell_environment(), "UV_PROJECT_ENVIRONMENT": str(foreign)}
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(foreign))
    run = deployment.host.run

    def execute(argv):
        if argv[0] == deployment.host.executable:
            return subprocess.run(argv, capture_output=True, text=True, timeout=10)
        return run(argv)

    deployment.host.run = execute
    assert cli.main(["service", "upgrade", *(["--dry-run"] if dry_run else [])]) == 1
    assert deployment.events == []
    assert deployment.state.running
    assert not foreign.exists()
    error = capsys.readouterr().err
    assert "UV_PROJECT_ENVIRONMENT" in error and str(environment) in error


def test_checkout_upgrade_pins_real_sync_to_preflight_interpreter(deployment, tmp_path, monkeypatch):
    environment, foreign = tmp_path / "service venv", tmp_path / "other-venv"
    for path in (environment, foreign):
        venv.EnvBuilder().create(path)
    python = str(environment / "bin/python")
    wheel = tmp_path / "sync_probe-1.0.0-py3-none-any.whl"
    metadata = "sync_probe-1.0.0.dist-info"
    files = {
        "sync_probe.py": "VALUE = 'installed'\n",
        f"{metadata}/METADATA": "Metadata-Version: 2.1\nName: sync-probe\nVersion: 1.0.0\n",
        f"{metadata}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    files[f"{metadata}/RECORD"] = "".join(f"{name},,\n" for name in (*files, f"{metadata}/RECORD"))
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "sync-fixture"\nversion = "1.0.0"\nrequires-python = ">=3.11"\n'
        f'[project.optional-dependencies]\ntest = ["sync-probe @ {wheel.as_uri()}"]\n')
    deployment.host.executable = python
    deployment.host.environ = {**shell_environment(), "HOME": str(deployment.host.home),
        "UV_PROJECT_ENVIRONMENT": environment.name, "UV_OFFLINE": "1", "UV_NO_CONFIG": "1",
        "UV_CACHE_DIR": str(tmp_path / "uv-cache"), "UV_PYTHON_DOWNLOADS": "never"}
    monkeypatch.setattr(service, "_install_target", _REAL_INSTALLER)
    operation, git = deployment.host.system_operation, deployment.host.run

    def drain(port, token, name, args, **kwargs):
        if name == "drain":
            monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(foreign))
            deployment.host.environ["UV_PROJECT_ENVIRONMENT"] = str(foreign)
        return operation(port, token, name, args)

    def run(argv, *, env=None):
        if argv[0] == "git":
            return git(argv)
        result = subprocess.run(argv, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
        if argv[:2] == ["uv", "sync"]:
            assert not deployment.state.running
            assert result.returncode == 0, result.stderr
            deployment.scenario.current = deployment.scenario.target
        return result

    deployment.host.system_operation, deployment.host.run = drain, run
    assert cli.main(["service", "upgrade"]) == 0
    assert report(deployment)["status"] == "ok"
    probe = ["-I", "-c", "import sync_probe; print(sync_probe.VALUE)"]
    installed = subprocess.run([python, *probe], capture_output=True, text=True, timeout=10)
    assert installed.returncode == 0 and installed.stdout.strip() == "installed"
    untouched = subprocess.run([str(foreign / "bin/python"), *probe], capture_output=True, text=True, timeout=10)
    assert untouched.returncode != 0 and "ModuleNotFoundError" in untouched.stderr


@pytest.mark.parametrize("wheel", [False, True])
@pytest.mark.parametrize("dry_run", [False, True])
def test_checkout_must_be_its_package_root_but_wheel_allows_any_cwd(
        deployment, monkeypatch, wheel, dry_run, capsys):
    deployment.host.package_root = deployment.host.cwd / "other-checkout"
    monkeypatch.setattr(components, "manifest_from_wheel", lambda *args: deployment.scenario.target)
    flags = (["--to", "target.whl"] if wheel else []) + (["--dry-run"] if dry_run else [])
    assert cli.main(["service", "upgrade", *flags]) == (0 if wheel else 1)
    if not wheel:
        assert deployment.events == []
        assert str(deployment.host.package_root) in capsys.readouterr().err


@pytest.mark.parametrize("case", ["exited", "restarted_by_manager", "port_taken", "port_taken_known", "pid_alive",
                                 "shutting_down", "shutting_down_forever"])
def test_service_that_exits_during_drain_is_started_again_only_when_nothing_runs(
        deployment, case, capsys):
    shutting_down = case in ("shutting_down", "shutting_down_forever")
    shutdown_started = []

    def operation(port, token, name, args, **kwargs):
        deployment.events.append(name)
        if name == "drain":
            return {"phase": "draining", "waiting": {"runs": []}}
        if name == "drain_status":
            if deployment.events.count("drain_status") == 1:
                shutdown_started.append(deployment.elapsed[0])
                if not shutting_down:
                    deployment.state.running = case == "restarted_by_manager"
                    deployment.state.pid = 123456790 if deployment.state.running else None
                raise service.ServiceError("connection refused")
            return {"phase": "drained"}
        if name == "health":
            if case == "port_taken_known":
                return deployment.responses.health(123456791)
            raise service.ServiceError("health unavailable")
        assert name == "drain_cancel"
        return {"phase": "serving"}

    def alive(pid):
        if case == "shutting_down":
            if deployment.elapsed[0] < shutdown_started[0] + 3:
                return True
            deployment.state.running = False
            deployment.state.pid = None
        return case in ("pid_alive", "shutting_down_forever")

    deployment.host.system_operation = operation
    deployment.host.pid_alive = alive
    deployment.host.port_in_use = lambda *args: case in ("port_taken", "port_taken_known")
    deployment.host.get_status = lambda *args, **kwargs: (
        deployment.responses.status if deployment.state.running and (not shutting_down or not shutdown_started or "start" in deployment.events) else None)

    assert cli.main(["service", "upgrade"]) == 1
    assert "install" not in deployment.events
    assert deployment.events[-1] == "drain_cancel"
    data = report(deployment)
    assert data["status"] == "failed"
    error = capsys.readouterr().err
    if case in ("exited", "shutting_down"):
        assert deployment.events.count("start") == 1
        assert deployment.state.running
        assert data["serving"] is True
        assert data["running_code_fingerprint"] == deployment.scenario.current.components["control_plane"]
        assert "serving: yes" in error
    else:
        assert "start" not in deployment.events
    if shutting_down:
        assert deployment.events.count("drain_status") == 1
        assert deployment.elapsed[0] - shutdown_started[0] == (
            3 if case == "shutting_down" else service._STOP_WAIT_SECONDS)
    if case == "shutting_down_forever":
        assert data["serving"] is False
        assert data["restart_hint"] == "looper service restart"
        assert "serving: no" in error
        assert "looper service restart" in error
    if case in ("pid_alive", "shutting_down_forever"):
        assert "old service process 123456789 is still running" in data["recovery_error"]
    if case in ("port_taken", "port_taken_known"):
        assert "port 18841 is served by another process" in data["recovery_error"]
        assert "not starting a second server" in data["recovery_error"]
        if case == "port_taken_known":
            assert "pid 123456791" in data["recovery_error"]


@pytest.mark.parametrize("command", [["upgrade"], ["restart", "--drain"]], ids=["upgrade", "restart"])
@pytest.mark.parametrize("case", ["listener_closes_late", "still_serving", "health_recovers", "stalled", "port_taken_after_exit"])
def test_upgrade_recovery_decides_after_the_wait_whatever_the_first_port_probe_saw(
        deployment, case, command, capsys):
    failed_poll = []

    def operation(port, token, name, args, **kwargs):
        deployment.events.append(name)
        if name == "drain":
            return {"phase": "draining", "waiting": {"runs": []}}
        if name == "drain_status":
            assert not failed_poll, "recovery must not renew the drain"
            failed_poll.append(deployment.elapsed[0])
            raise service.ServiceError("timed out")
        if name == "health":
            if case == "still_serving" or (case == "health_recovers" and deployment.elapsed[0] >= failed_poll[0] + 1):
                return deployment.responses.health(123456789)
            if case == "stalled":
                raise service.ServiceError("health timed out")
            raise OSError("connection refused")
        assert name == "drain_cancel"
        return {"phase": "serving"}

    def alive(pid):
        if pid != 123456789:
            return deployment.state.pid == pid
        if case in ("still_serving", "health_recovers", "stalled") or not failed_poll:
            return True
        if deployment.elapsed[0] < failed_poll[0] + 3:
            return True
        if "start" not in deployment.events:
            deployment.state.running = False
            deployment.state.pid = None
        return False

    def status(*args, **kwargs):
        if not failed_poll or "start" in deployment.events or case in ("still_serving", "health_recovers"):
            return deployment.responses.status
        return None

    deployment.host.system_operation = operation
    deployment.host.pid_alive = alive
    deployment.host.port_in_use = lambda *args: (
        case != "listener_closes_late" or not failed_poll or deployment.elapsed[0] < failed_poll[0] + 1)
    deployment.host.get_status = status

    assert cli.main(["service", *command]) == 1
    data = report(deployment)
    error = capsys.readouterr().err
    assert data["status"] == "failed"
    assert "install" not in deployment.events
    assert deployment.events[-1] == "drain_cancel"
    assert deployment.events.count("start") == int(case == "listener_closes_late")
    assert data["serving"] is (case in ("listener_closes_late", "still_serving", "health_recovers"))
    assert deployment.elapsed[0] - failed_poll[0] == (
        0 if case == "still_serving" else 1 if case == "health_recovers" else service._STOP_WAIT_SECONDS if case == "stalled" else 3)
    if case == "listener_closes_late":
        assert deployment.state.running
        assert "serving: yes" in error
    if case in ("listener_closes_late", "still_serving", "health_recovers"):
        assert "recovery_error" not in data
    elif case == "stalled":
        assert "old service process 123456789 is still running" in data["recovery_error"]
    else:
        assert "port 18841 is served by another process" in data["recovery_error"]


@pytest.mark.parametrize("pid, response_delay", [(123456790, 3), (None, 3), (123456790, 6)])
def test_manager_restart_during_drain_waits_for_serving_without_starting(
        deployment, pid, response_delay, capsys):
    restart_time = []

    def operation(port, token, name, args, **kwargs):
        deployment.events.append(name)
        if name == "drain":
            return {"phase": "draining", "waiting": {"runs": []}}
        if name == "drain_status":
            deployment.state.pid = pid
            restart_time.append(deployment.elapsed[0])
            raise service.ServiceError("connection refused")
        assert name == "drain_cancel"
        return {"phase": "serving"}

    deployment.host.system_operation = operation
    def status(*args, timeout=3):
        assert timeout == service._UPGRADE_READ_TIMEOUT_SECONDS
        return (deployment.responses.status
                if not restart_time or deployment.elapsed[0] >= restart_time[0] + response_delay else None)

    deployment.host.get_status = status
    assert cli.main(["service", "upgrade", "--timeout", "5"]) == 1
    assert "start" not in deployment.events
    assert "stop" not in deployment.events
    assert "install" not in deployment.events
    assert deployment.elapsed[0] - restart_time[0] == min(response_delay, 5)
    data = report(deployment)
    serving = response_delay <= 5
    assert data["serving"] is serving
    assert data["running_code_fingerprint"] == (
        deployment.scenario.current.components["control_plane"] if serving else None)
    assert "restart_hint" not in data
    if not serving:
        assert data["starting"] is True
    assert ("serving: yes" if serving else "starting: yes") in capsys.readouterr().err


@pytest.mark.parametrize("late_exit", [True, False])
@pytest.mark.parametrize("manager_readable", [True, False])
def test_stop_timeout_recovers_a_late_exit_and_cancels_drain(
        deployment, late_exit, manager_readable, capsys):
    mgr = service.manager(deployment.host, "test")
    stop_deadline = []
    original_stop = mgr.stop

    def stop():
        if stop_deadline:
            original_stop()
            return
        deployment.events.append("stop")
        deployment.elapsed[0] += service._STOP_WAIT_SECONDS
        stop_deadline.append(deployment.elapsed[0])
        raise service.ServiceError("stop deadline passed")

    def state():
        if not manager_readable and "stop" in deployment.events and "start" not in deployment.events:
            raise service.ServiceError("manager unavailable")
        return deployment.state

    def alive(pid):
        living = not late_exit or deployment.elapsed[0] <= stop_deadline[0]
        if not living:
            deployment.state.running = False
            deployment.state.pid = None
        return living

    mgr.stop, mgr.state = stop, state
    deployment.host.pid_alive = alive
    assert cli.main(["service", "upgrade"]) == 1
    assert deployment.events.count("start") == int(late_exit)
    assert "install" not in deployment.events
    assert deployment.events[-1] == "drain_cancel"
    data = report(deployment)
    assert data["status"] == "failed"
    assert ("recovery_error" in data) is not late_exit
    if not late_exit:
        assert "old service process 123456789 is still running" in data["recovery_error"]
    assert "serving: yes" in capsys.readouterr().err


@pytest.mark.parametrize("renew_error", [None, service.ServiceError, OSError])
def test_stop_wait_renews_drain_best_effort(deployment, renew_error):
    deployment.statuses[:] = [{"phase": "drained"}]
    deployment.host.pid_alive = lambda pid: deployment.elapsed[0] < 2 * service._POLL_SECONDS
    operation = deployment.host.system_operation

    def renew(port, token, name, args, **kwargs):
        result = operation(port, token, name, args)
        if name == "drain_status" and renew_error is not None:
            raise renew_error("old service no longer answers")
        return result

    deployment.host.system_operation = renew
    assert cli.main(["service", "upgrade"]) == 0
    assert deployment.events.count("drain_status") == 2


@pytest.mark.parametrize("live_pid", [False, True])
def test_failed_start_stops_the_unit_before_retry_even_without_a_live_pid(deployment, live_pid):
    mgr = service.manager(deployment.host, "test")
    start = mgr.start

    def fail_once():
        if deployment.events.count("start") == 0:
            deployment.events.append("start")
            deployment.state.running = live_pid
            deployment.state.pid = 123456790 if live_pid else None
            raise service.ServiceError("first start failed")
        start()

    mgr.start = fail_once
    deployment.host.pid_alive = lambda pid: deployment.state.pid == pid
    assert cli.main(["service", "upgrade"]) == 1
    assert deployment.events.count("start") == 2
    assert deployment.events.count("stop") == 2
    assert report(deployment)["serving"] is True


@pytest.mark.parametrize("deadline", [False, True])
def test_full_install_only_after_drain_and_old_process_exit(deployment, deadline, capsys):
    if deadline:
        deployment.statuses[:] = [{"phase": "draining", "deadline_passed": True, "waiting": {"runs": [
            {"worker_id": "worker-at-deadline", "role": "reviewer"}]}}]
    assert cli.main(["service", "upgrade", "--to", "candidate"]) == 0
    assert deployment.events[-3:] == ["stop", "install", "start"]
    data = report(deployment)
    assert data["status"] == "ok"
    assert data["plan"] == "FULL"
    assert data["installed_package_version"] == "1.0.1"
    assert data["interrupted"] == ([{"worker_id": "worker-at-deadline", "role": "reviewer", "reason": "deadline"}]
                                     if deadline else [])
    assert json.dumps(data, sort_keys=True) in capsys.readouterr().out


def test_no_force_cancels_deadline_without_stopping_or_installing(deployment, capsys):
    deployment.statuses[:] = [{"phase": "draining", "deadline_passed": True}]
    assert cli.main(["service", "upgrade", "--no-force"]) == 1
    assert deployment.events == ["drain", "drain_cancel"]
    assert deployment.state.running
    assert report(deployment)["status"] == "failed"
    assert "--no-force" in capsys.readouterr().err


@pytest.mark.parametrize("finishes_at,wait_seconds,poll_seconds,polls_expected", [
    (15, 30, 15, [0, 15]), (30, 30, 15, [0, 15, 30]), (None, 30, 15, [0, 15, 30]),
    (None, 7, 15, [0, 7]), (0.5, 1, 0.25, [0, 0.25, 0.5]),
])
def test_control_plane_preflight_waits_without_draining(
        deployment, monkeypatch, capsys, finishes_at, wait_seconds, poll_seconds, polls_expected):
    monkeypatch.setattr(service, "_PREFLIGHT_POLL_SECONDS", poll_seconds)
    deployment.responses.status["keepers"] = {"mode": "on", "pending": 0}
    operation = deployment.host.system_operation
    polls = []
    blocked = {"worker_id": "plain-worker", "runtime_id": "codex", "keepable": False,
               "role": "worker", "since": "2026-01-01T00:00:00+00:00"}

    def preflight(port, token, name, args, **kwargs):
        if name == "drain_status" and "drain" not in deployment.events:
            assert kwargs["timeout"] == service._UPGRADE_READ_TIMEOUT_SECONDS
            polls.append(deployment.elapsed[0])
            runs = [blocked] if finishes_at is None or deployment.elapsed[0] < finishes_at else []
            return {"phase": "serving", "waiting": {"runs": runs + [
                {"worker_id": "kept-worker", "keepable": True}]}}
        if name == "drain":
            assert finishes_at is not None and deployment.elapsed[0] >= finishes_at
        return operation(port, token, name, args)

    deployment.host.system_operation = preflight
    result = cli.main(["service", "upgrade", "--no-force", "--preflight-wait", str(wait_seconds)])
    data = report(deployment)
    assert polls == polls_expected
    assert deployment.sleeps[:len(polls) - 1] == [b - a for a, b in zip(polls, polls[1:])]
    assert data["preflight_wait_seconds"] == (finishes_at or wait_seconds)
    if finishes_at is None:
        assert result == 1 and deployment.events == []
        assert data["drain_seconds"] == 0 and data["serving"] is True
        assert data["blockers"]["non_keepable_runs"][0]["runtime_id"] == "codex"
        assert data["blockers"]["non_keepable_runs"][0]["age_seconds"] > 0
        error = capsys.readouterr().err
        for text in ("1 non-keepable runs are in flight", "plain-worker", "codex", "age_seconds",
                     "nothing was drained", "deploy again later"):
            assert text in error
    else:
        assert result == 0
        assert deployment.events[:2] == ["drain", "drain_status"]


@pytest.mark.parametrize("kind,no_force,wait", [
    (UpgradeKind.CONTROL_PLANE, True, "0"),
    (UpgradeKind.CONTROL_PLANE, False, "30"),
    (UpgradeKind.FULL, True, "30"),
])
def test_preflight_leaves_other_upgrade_flows_unchanged(deployment, monkeypatch, kind, no_force, wait):
    import looper.upgrade
    monkeypatch.setattr(looper.upgrade, "decide", lambda *args, **kwargs: UpgradePlan(kind, (), ()))
    deployment.statuses[0]["waiting"]["runs"] = [
        {"worker_id": "plain-worker", "runtime_id": "codex", "keepable": False}]
    flags = ["--no-force"] if no_force else []
    assert cli.main(["service", "upgrade", "--preflight-wait", wait, *flags]) == 0
    assert deployment.events == ["drain", "drain_status", "stop", "install", "start"]
    assert report(deployment)["preflight_wait_seconds"] == 0


@pytest.mark.parametrize("summary_seconds", [60, 1])
def test_cancelled_drain_reports_last_blockers_and_periodic_progress(deployment, monkeypatch, capsys, summary_seconds):
    monkeypatch.setattr(service, "_DRAIN_SUMMARY_SECONDS", summary_seconds)
    deployment.responses.status["keepers"] = {"mode": "on", "pending": 0}
    waiting = {"runs": [{"worker_id": "plain-worker", "runtime_id": "codex", "keepable": False,
                         "since": "2026-01-01T00:00:00+00:00"},
                        {"worker_id": "kept-worker", "keepable": True}],
               "manager_turns": ["manager"], "planner_turns": ["planner-task"],
               "gates": 2, "waits": 3, "consults": 1, "starting": 1}
    deployment.statuses[:] = [{"phase": "draining", "waiting": {"manager_turns": ["old-turn"]}},
                             {"phase": "draining", "waiting": waiting}]
    assert cli.main(["service", "upgrade", "--no-force", "--drain-timeout", str(2 * summary_seconds)]) == 1
    data = report(deployment)
    blockers = data["blockers"]
    assert len(blockers["non_keepable_runs"]) == 1
    assert blockers["non_keepable_runs"][0]["worker_id"] == "plain-worker"
    assert blockers["manager_turns"] == ["manager"]
    assert blockers["planner_turns"] == ["planner-task"]
    assert "old-turn" not in data["error"]
    assert (blockers["gates"], blockers["waits"], blockers["consults"], blockers["starting"]) == (2, 3, 1, 1)
    for text in ("plain-worker", "codex", "planner-task", "manager", "gates=2", "waits=3"):
        assert text in data["error"]
    output = capsys.readouterr()
    progress = [line for line in output.err.splitlines() if line.startswith("drain waiting")]
    assert len(progress) == 2
    assert [line.split(":", 1)[0] for line in progress] == [
        f"drain waiting ({seconds}s)" for seconds in (summary_seconds, 2 * summary_seconds)]
    assert all("plain-worker" in line and "gates=2" in line for line in progress)
    assert "drain_cancel" in deployment.events and "stop" not in deployment.events


def test_failed_upgrade_slow_status_probe_still_reports_serving(deployment):
    deployment.statuses[:] = [{"phase": "draining", "deadline_passed": True}]
    probes = []

    def slow_status(*args, timeout=3):
        probes.append(timeout)
        return deployment.responses.status if timeout >= 4 else None

    deployment.host.get_status = slow_status
    assert cli.main(["service", "upgrade", "--no-force"]) == 1
    assert report(deployment)["serving"] is True
    assert probes == [service._UPGRADE_READ_TIMEOUT_SECONDS] * 2


@pytest.mark.parametrize("failures,preflight,error", [
    (2, False, "wrapped"), (2, True, "wrapped"), (3, False, "wrapped"),
    (2, False, "url"), (2, False, "raw"), (2, False, "lease_lost"), (1, False, "other"),
])
def test_upgrade_drain_status_retries_only_transient_timeouts(deployment, failures, preflight, error):
    deployment.responses.status["keepers"] = {"mode": "on", "pending": 0}
    operation = deployment.host.system_operation
    attempts = []

    def flaky(port, token, name, args, **kwargs):
        if name == "drain_status":
            attempts.append(kwargs["timeout"])
            if len(attempts) <= failures:
                if error == "other":
                    raise service.ServiceError("connection refused")
                if error == "raw":
                    raise TimeoutError("timed out")
                try:
                    if error == "url":
                        raise urllib.error.URLError(TimeoutError("timed out"))
                    raise TimeoutError("timed out")
                except OSError as exc:
                    raise service.ServiceError("/api/v1/system/drain_status failed: timed out") from exc
            if error == "lease_lost":
                return {"phase": "serving"}
            if preflight and "drain" not in deployment.events:
                return {"phase": "serving", "waiting": {"runs": []}}
        return operation(port, token, name, args)

    deployment.host.system_operation = flaky
    flags = ["--no-force", "--preflight-wait", "30"] if preflight else []
    failed = failures == 3 or error in ("lease_lost", "other")
    assert cli.main(["service", "upgrade", *flags]) == int(failed)
    assert attempts == [service._UPGRADE_READ_TIMEOUT_SECONDS] * (1 if error == "other" else 3 + int(preflight))
    if failed:
        assert "drain_cancel" in deployment.events and "install" not in deployment.events
        assert "stop" not in deployment.events


@pytest.mark.parametrize("value", ["-1", "nan", "inf"])
def test_invalid_preflight_wait_refused_before_mutation(deployment, value):
    assert cli.main(["service", "upgrade", "--preflight-wait", value]) == 1
    assert deployment.events == []


@pytest.mark.parametrize("failure", ["stop_error", "stop_then_error", "install_error", "process_lingers"])
def test_failure_before_restart_cancels_drain_and_recovers_serving(deployment, failure):
    setattr(deployment.scenario, failure, True)
    assert cli.main(["service", "upgrade"]) == 1
    assert deployment.events[-1] == "drain_cancel"
    assert "install" not in deployment.events or failure == "install_error"
    assert deployment.state.running or failure == "process_lingers"
    assert report(deployment)["status"] == "failed"


def test_lost_drain_response_also_attempts_cancel(deployment):
    def operation(port, token, name, args, **kwargs):
        deployment.events.append(name)
        if name == "drain":
            raise service.ServiceError("lost response")
        return {"phase": "serving"}
    deployment.host.system_operation = operation
    assert cli.main(["service", "upgrade"]) == 1
    assert deployment.events == ["drain", "drain_cancel"]


def test_restart_drain_has_no_install_step(deployment):
    assert cli.main(["service", "restart", "--drain", "--drain-timeout", "5"]) == 0
    assert deployment.events == ["drain", "drain_status", "stop", "start"]
    assert report(deployment)["installed_package_version"] == "1.0.0"


def test_control_plane_retains_turns_drain_branch(deployment, monkeypatch):
    def operation(port, token, name, args, **kwargs):
        assert name == "drain"
        assert args == {"scope": "turns", "timeout_seconds": 180}
        return {"phase": "drained"}
    deployment.host.system_operation = operation
    plan = UpgradePlan(UpgradeKind.CONTROL_PLANE, ("compatible keepers",), ("control_plane",))
    mgr = service.manager(deployment.host, "test")
    result = service._execute_plan(deployment.host, mgr, port=18841, root=deployment.root,
        log_path=deployment.root / "logs/serve.log", plan=plan, running=manifest(), target=None,
        installer=None, timeout=120, drain_timeout=180, no_force=False)
    assert "CONTROL_PLANE" in result
    assert deployment.events == ["stop", "start"]


def test_full_verifies_components_after_restart(deployment):
    deployment.scenario.verify_error = True
    assert cli.main(["service", "upgrade"]) == 1
    assert "does not match the target" in report(deployment)["error"]


def test_atomic_dashboard_publication_replaces_nonempty_directory(tmp_path):
    old, staged = tmp_path / "dist", tmp_path / "staged"
    old.mkdir()
    staged.mkdir()
    (old / "index.html").write_text("old")
    (old / "old.js").write_text("old asset")
    (staged / "index.html").write_text("new")
    service._swap_directory(staged, old)
    assert (old / "index.html").read_text() == "new"
    assert not (old / "old.js").exists()
    assert (staged / "index.html").read_text() == "old"


@pytest.mark.parametrize("pip_available", [True, False])
def test_wheel_installer_targets_current_interpreter(deployment, pip_available):
    commands = []

    def run(argv, **kwargs):
        if "-c" in argv:
            return subprocess.CompletedProcess(argv, 0, wheel_paths(deployment.host), "")
        commands.append(list(argv))
        return subprocess.CompletedProcess(argv, 0 if pip_available or argv[-1] != "--version" else 1, "", "")

    deployment.host.run = run
    # The production installer is replaced by the ordering fixture, so restore
    # the original from a saved reference below for this command-boundary test.
    _REAL_INSTALLER(deployment.host, "/candidate.whl", wheel=True, build_web=False, dependencies=True)
    prefix = str(deployment.host.cwd / ".venv")
    expected = (["python", "-I", "-m", "pip", "install", "--force-reinstall"] if pip_available else
                ["uv", "pip", "install", "--python", "python", "--reinstall"])
    assert commands == [["python", "-I", "-m", "pip", "--version"],
                        [*expected, "--prefix", prefix, "/candidate.whl"]]


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf"])
def test_invalid_drain_deadline_refused_without_any_mutation(deployment, value):
    assert cli.main(["service", "upgrade", "--drain-timeout", value]) == 1
    assert deployment.events == []


def test_web_verifies_served_index_and_asset_fingerprint(deployment):
    target = manifest("web", "1.0.1")
    deployment.scenario.current = target
    deployment.host.get_index = lambda port, token, **kwargs: b"installed page"
    plan = UpgradePlan(UpgradeKind.WEB_ONLY, ("web changed",), ("web",))
    with pytest.raises(service.ServiceError, match="does not match the installed build"):
        service._execute_plan(deployment.host, service.manager(deployment.host, "test"),
            port=18841, root=deployment.root, log_path=deployment.root / "logs/serve.log", plan=plan,
            running=manifest(), target=target, installer=lambda: (b"installed page", "0" * 64),
            timeout=120, drain_timeout=1200, no_force=False)
    assert deployment.events == []


def test_full_refuses_an_http_service_not_owned_by_the_service_manager(deployment):
    # A manual serve with the same runtime root can answer HTTP while the
    # installed service unit is stopped. Its PID cannot be confirmed exited.
    deployment.state.running = False
    deployment.state.pid = None
    assert cli.main(["service", "upgrade"]) == 1
    assert deployment.events == []


@pytest.mark.parametrize("command", [["upgrade"], ["restart", "--drain"]])
@pytest.mark.parametrize("sig", [signal.SIGHUP, signal.SIGTERM])
def test_terminated_cli_cancels_drain_and_restores_signal_handlers(deployment, tmp_path, command, sig):
    outcome = tmp_path / "termination.json"

    def run():
        previous = {s: signal.getsignal(s) for s in (signal.SIGHUP, signal.SIGTERM)}
        deployment.host.sleep = lambda seconds: os.kill(os.getpid(), sig)
        try:
            cli.main(["service", *command])
        finally:
            outcome.write_text(json.dumps({"events": deployment.events,
                "restored": all(signal.getsignal(s) == handler for s, handler in previous.items())}))

    process = multiprocessing.get_context("fork").Process(target=run)
    process.start()
    try:
        process.join(5)
        assert not process.is_alive()
        assert process.exitcode == 128 + sig
        data = json.loads(outcome.read_text())
        assert data == {"events": ["drain", "drain_cancel"], "restored": True}
        assert report(deployment)["status"] == "failed"
    finally:
        if process.is_alive():
            process.kill()
        process.join(5)
        process.close()


@pytest.mark.parametrize("build_web", [True, False], ids=["web_only", "noop"])
def test_wheel_dashboard_is_staged_and_published_atomically_while_http_serves(
        deployment, tmp_path, monkeypatch, build_web):
    from tests.test_api_v1_auth import TOKEN, _send_raw, _serving

    wheel = tmp_path / "dashboard-update.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("looper/web/dashboard/index.html", "new dashboard")
        archive.writestr("looper/web/dashboard/assets/app.js", "new script")
        archive.writestr("looper/__init__.py", "target Python code")
    static = tmp_path / "dashboard"
    static.mkdir()
    (static / "assets").mkdir()
    (static / "assets/app.js").write_text("old script")
    monkeypatch.setenv("PYTEST_LOOPER_STATIC_DIR", str(static))
    installs = []

    def install(argv, **kwargs):
        if "-c" in argv:
            return subprocess.CompletedProcess(argv, 0, wheel_paths(deployment.host), "")
        if "install" in argv:
            assert "--no-deps" in argv
            with zipfile.ZipFile(argv[-1]) as archive:
                assert archive.read("looper/__init__.py") == b"target Python code"
                assert not any(name.startswith("looper/web/dashboard/") for name in archive.namelist())
            installs.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    deployment.host.run = install
    swap = service._swap_directory
    publications = []

    async def run():
        async with _serving(static, listen=True) as server:
            loop = asyncio.get_running_loop()

            def read(path):
                return asyncio.run_coroutine_threadsafe(_send_raw(server, "GET " + path,
                    {"Authorization": f"Bearer {TOKEN}"}), loop).result(2)

            def publish(staged, destination):
                assert destination == static
                assert read("/")[2] == "<html>dashboard</html>"
                assert read("/assets/app.js")[2] == "old script"
                assert (staged / "index.html").read_text() == "new dashboard"
                assert (staged / "assets/app.js").read_text() == "new script"
                swap(staged, destination)
                assert read("/")[2] == "new dashboard"
                assert read("/assets/app.js")[2] == "new script"
                publications.append(destination)

            monkeypatch.setattr(service, "_swap_directory", publish)
            # Server startup snapshots the checkout's manifest before listening;
            # keep that unrelated work outside the live-installation deadline.
            expected = await asyncio.wait_for(asyncio.to_thread(
                _REAL_INSTALLER, deployment.host, str(wheel),
                wheel=True, build_web=build_web, dependencies=False), 10)
            assert expected == (b"new dashboard", components.web_fingerprints(static)[1])

    asyncio.run(run())
    assert publications == [static]
    assert len(installs) == 1
    assert not list(tmp_path.glob(".dist-upgrade-*"))


def test_cli_repeated_wheel_upgrade_preserves_dashboard_without_dependency_reinstall(deployment, tmp_path, monkeypatch):
    static = tmp_path / "looper/web/dashboard"
    static.mkdir(parents=True)
    files = {"index.html": b"dashboard", "assets/app.js": b"script"}
    wheel = tmp_path / "same-version.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, data in files.items():
            path = static / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            archive.writestr("looper/web/dashboard/" + name, data)
    monkeypatch.setenv("PYTEST_LOOPER_STATIC_DIR", str(static))
    monkeypatch.setattr(components, "manifest_from_wheel", lambda path: deployment.scenario.current)
    monkeypatch.setattr(service, "_install_target", _REAL_INSTALLER)
    installs = []

    def install(argv, **kwargs):
        if "-c" in argv:
            return subprocess.CompletedProcess(argv, 0, wheel_paths(deployment.host), "")
        if "install" in argv:
            assert "--no-deps" in argv
            with zipfile.ZipFile(argv[-1]) as archive:
                assert not any(name.startswith("looper/web/dashboard/") for name in archive.namelist())
            installs.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    deployment.host.run = install

    for _ in range(2):
        assert cli.main(["service", "upgrade", "--to", str(wheel)]) == 0
        assert report(deployment)["plan"] == "NOOP"
        assert report(deployment)["status"] == "ok"
        assert {p.relative_to(static).as_posix(): p.read_bytes()
                for p in static.rglob("*") if p.is_file()} == files
    assert deployment.events == []
    assert len(installs) == 2
    assert not list(tmp_path.glob(".dist-upgrade-*"))


@pytest.mark.parametrize("pip_available", [True, False], ids=["pip", "uv"])
@pytest.mark.parametrize("change", [None, "web", "control_plane"], ids=["noop", "web_only", "full"])
def test_wheel_upgrade_installs_cli_code_and_metadata_in_service_environment(
        deployment, tmp_path, monkeypatch, pip_available, change):
    environment = tmp_path / "venv"
    venv.EnvBuilder().create(environment)
    python = str(environment / "bin/python")
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setenv("PIP_DISABLE_PIP_VERSION_CHECK", "1")
    monkeypatch.setenv("PIP_NO_COMPILE", "1")
    monkeypatch.setenv("PIP_CONFIG_FILE", os.devnull)
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))

    def execute(argv, *, env=None):
        return subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True, timeout=30,
                              env=env if env is not None else
                              {k: v for k, v in os.environ.items() if k != "PYTHONPATH"})

    wheels = []
    for version, marker in (("1.0.0", "old"), ("1.0.1", "fixed")):
        wheel = tmp_path / f"looper-{version}-py3-none-any.whl"
        metadata = f"looper-{version}.dist-info"
        files = {
            "looper/__init__.py": f"__version__ = {version!r}\n",
            "looper/cli.py": ("from . import __version__\nfrom .agents.service import MARKER\n"
                              f"def main(): print(__version__, {marker!r}, MARKER)\n"),
            "looper/agents/__init__.py": "",
            "looper/agents/service.py": f"MARKER = {marker!r}\n",
            "looper/web/dashboard/index.html": "complete dashboard",
            "looper/web/dashboard/assets/app.js": "complete script",
            f"{metadata}/METADATA": f"Metadata-Version: 2.1\nName: looper\nVersion: {version}\n",
            f"{metadata}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
            f"{metadata}/entry_points.txt": "[console_scripts]\nlooper = looper.cli:main\n",
        }
        files[f"{metadata}/RECORD"] = "".join(f"{name},,\n" for name in (*files, f"{metadata}/RECORD"))
        with zipfile.ZipFile(wheel, "w") as archive:
            for name, content in files.items():
                archive.writestr(name, content)
        wheels.append(wheel)
    site = Path(execute([python, "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"]).stdout.strip())
    # Run the real bundled pip from its wheel, without reinstalling pip/setuptools in every case.
    pip_wheel = next((Path(ensurepip.__file__).parent / "_bundled").glob("pip-*.whl"))
    (site / "pip.pth").write_text(str(pip_wheel) + "\n")
    installed = execute([python, "-m", "pip", "install", "--no-deps", str(wheels[0])])
    assert installed.returncode == 0, installed.stderr
    static = site / "looper/web/dashboard"
    original = {p.relative_to(static).as_posix(): p.read_bytes() for p in static.rglob("*") if p.is_file()}
    monkeypatch.setenv("PYTEST_LOOPER_STATIC_DIR", str(static))
    monkeypatch.setattr(service, "__file__", str(site / "looper/agents/service.py"))
    monkeypatch.setattr(service, "_install_target", _REAL_INSTALLER)
    deployment.host.executable = python
    deployment.host.package_root = site
    deployment.scenario.target = manifest(change, version="1.0.1")
    monkeypatch.setattr(components, "manifest_from_wheel", lambda path: deployment.scenario.target)
    installations = []
    restarts = change == "control_plane"

    def run(argv, *, env=None):
        assert {p.relative_to(static).as_posix(): p.read_bytes()
                for p in static.rglob("*") if p.is_file()} == original
        if argv[-1] == "--version" and not pip_available:
            return subprocess.CompletedProcess(argv, 1, "", "pip not installed")
        if "install" in argv:
            with zipfile.ZipFile(argv[-1]) as archive:
                assert "looper/cli.py" in archive.namelist()
                assert "looper/agents/service.py" in archive.namelist()
                if "--no-deps" in argv:
                    assert not any(name.startswith("looper/web/dashboard/") for name in archive.namelist())
            if "--no-deps" in argv:
                assert all("looper/web/dashboard/" not in p.read_text()
                           for p in site.glob("looper-*.dist-info/RECORD"))
            else:
                assert not deployment.state.running
            installations.append(list(argv))
        result = execute(argv, env=env)
        assert {p.relative_to(static).as_posix(): p.read_bytes()
                for p in static.rglob("*") if p.is_file()} == original
        return result

    deployment.host.run = run
    before = execute([str(environment / "bin/looper")])
    assert before.stdout.strip() == "1.0.0 old old"
    redirected = tmp_path / "redirected"
    pip_config = tmp_path / "pip.conf"
    pip_config.write_text(f"[install]\ntarget = {redirected / 'config'}\n")
    if change is None:
        monkeypatch.setenv("PIP_TARGET", str(redirected / "pip-target"))
    monkeypatch.setenv("PIP_CONFIG_FILE", str(pip_config))
    # A venv-local config must also be ignored, independently of PIP_CONFIG_FILE.
    (environment / "pip.conf").write_text(f"[install]\ntarget = {redirected / 'site-config'}\n")
    deployment.host.environ = shell_environment()
    operation = deployment.host.system_operation

    def drain(port, token, name, args, **kwargs):
        if name == "drain":
            # The installation must use the environment validated before draining.
            deployment.host.environ.update(PIP_TARGET=str(redirected / "after-drain"),
                                           PIP_PREFIX=str(redirected / "after-drain-prefix"))
            monkeypatch.setenv("PIP_TARGET", str(redirected / "after-drain"))
        return operation(port, token, name, args)

    deployment.host.system_operation = drain
    deployment.host.get_index = lambda *args, **kwargs: (static / "index.html").read_bytes()
    deployment.host.get_whoami = lambda *args, **kwargs: {
        "looper_version": "1.0.1" if restarts and installations else "1.0.0"}
    deployment.host.get_components = lambda *args, **kwargs: components.Manifest(
        "1.0.1" if restarts and installations else "1.0.0", "startup",
        (deployment.scenario.target if installations else deployment.scenario.current).components,
        deployment.scenario.current.adoption, {"web": components.web_fingerprints(static)[1]}).to_dict()
    for attempt in range(2):
        assert cli.main(["service", "upgrade", "--to", str(wheels[1])]) == 0
        data = report(deployment)
        assert data["plan"] == (("FULL" if restarts else "WEB_ONLY") if change and attempt == 0 else "NOOP")
        assert data["status"] == "ok"
        assert data["installed_package_version"] == "1.0.1"
        assert data["running_version"] == ("1.0.1" if restarts else "1.0.0")
        assert execute([str(environment / "bin/looper")]).stdout.strip() == "1.0.1 fixed fixed"
        metadata = execute([python, "-c", "from importlib.metadata import version; print(version('looper'))"])
        assert metadata.stdout.strip() == "1.0.1"
        assert not (site / "looper-1.0.0.dist-info").exists()
        record = (site / "looper-1.0.1.dist-info/RECORD").read_text()
        assert all("looper/web/dashboard/" + name + "," in record for name in original)
    assert len(installations) == 2
    assert ["--no-deps" in argv for argv in installations] == [not restarts, True]
    assert deployment.events == (["drain", "drain_status", "stop", "start"] if restarts else [])
    assert not redirected.exists()
    assert not list(static.parent.glob(".*-upgrade-*"))


@pytest.mark.parametrize("failure", ["missing_index", "unsafe_path", "install", "swap"])
@pytest.mark.parametrize("build_web", [True, False], ids=["web_only", "noop"])
def test_failed_wheel_dashboard_publication_preserves_all_current_files(
        deployment, tmp_path, monkeypatch, failure, build_web):
    static = tmp_path / "dashboard"
    static.mkdir()
    original = {"index.html": b"old dashboard", "app.js": b"old script"}
    for name, data in original.items():
        (static / name).write_bytes(data)
    monkeypatch.setenv("PYTEST_LOOPER_STATIC_DIR", str(static))
    old_record = tmp_path / "looper-1.0.0.dist-info/RECORD"
    if failure == "install":
        old_record.parent.mkdir()
        old_record.write_text("looper/web/dashboard/index.html,,\nlooper/cli.py,,\n")
        original_record = old_record.read_bytes()
    wheel = tmp_path / "dashboard-update.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("looper/web/dashboard/app.js", "new script")
        if failure != "missing_index":
            archive.writestr("looper/web/dashboard/index.html", "new dashboard")
        if failure == "unsafe_path":
            archive.writestr("looper/web/dashboard/../escaped.js", "unsafe")
    if failure == "swap":
        def fail(*args):
            raise service.ServiceError("atomic exchange refused")
        monkeypatch.setattr(service, "_swap_directory", fail)
    def install(argv, **kwargs):
        if "-c" in argv:
            return subprocess.CompletedProcess(argv, 0, wheel_paths(deployment.host), "")
        assert failure in ("install", "swap"), "invalid dashboard must fail before package installation"
        assert {p.name: p.read_bytes() for p in static.iterdir()} == original
        if "install" in argv:
            assert "--no-deps" in argv
            if failure == "install":
                assert "dashboard" not in old_record.read_text()
                return subprocess.CompletedProcess(argv, 1, "", "installation failed")
        return subprocess.CompletedProcess(argv, 0, "", "")

    deployment.host.run = install
    with pytest.raises(service.ServiceError):
        _REAL_INSTALLER(deployment.host, str(wheel), wheel=True, build_web=build_web, dependencies=False)
    assert {p.name: p.read_bytes() for p in static.iterdir()} == original
    if failure == "install":
        assert old_record.read_bytes() == original_record
    assert not (tmp_path / "escaped.js").exists()
    assert not list(tmp_path.glob(".dist-upgrade-*"))
    assert not list(tmp_path.glob(".wheel-upgrade-*"))


@pytest.fixture
def checkout_install(deployment, tmp_path):
    web = tmp_path / "web"
    (web / "src").mkdir(parents=True)
    (web / "src/app.ts").write_text("dashboard source")
    config = tmp_path / "looper/components.toml"
    config.parent.mkdir()
    config.write_bytes(components.CONFIG.read_bytes())
    commands = []
    sources = {"pyproject.toml": b"[project]\nname = 'target'\n",
               "web/src/app.ts": b"target dashboard source",
               "looper/components.toml": components.CONFIG.read_bytes(),
               "looper/components.py": Path(components.__file__).read_bytes()}

    def run(argv, **kwargs):
        commands.append(list(argv))
        if argv[:3] == [deployment.host.executable, "-I", "-c"]:
            return subprocess.CompletedProcess(argv, 0, str(tmp_path / ".venv"), "")
        if "archive" in argv:
            with tarfile.open(argv[argv.index("--output") + 1], "w") as archive:
                for name, content in sources.items():
                    entry = tarfile.TarInfo(name)
                    entry.size = len(content)
                    archive.addfile(entry, io.BytesIO(content))
        if "--outDir" in argv:
            staged = Path(argv[-1])
            (staged / "assets").mkdir()
            (staged / "index.html").write_text("new dashboard")
            (staged / "assets/app.js").write_text("script")
        return subprocess.CompletedProcess(argv, 0, "1" * 40 if "rev-parse" in argv else "", "")

    deployment.host.run = run
    return SimpleNamespace(host=deployment.host, web=web, commands=commands, sources=sources)


@pytest.mark.parametrize("kind", ["FULL", "CONTROL_PLANE", "WEB_ONLY"])
def test_checkout_build_precedes_drain_and_stop(deployment, checkout_install, monkeypatch, kind):
    target = manifest("web", "1.0.1")
    if kind != "WEB_ONLY":
        target.components["control_plane"] = "b" * 64
    deployment.scenario.target = target
    deployment.host.get_status = lambda *args, **kwargs: {**deployment.responses.status, "keepers": {
        "mode": "on" if kind == "CONTROL_PLANE" else "off", "pending": 0}}
    deployment.host.get_index = lambda *args, **kwargs: b"new dashboard"
    monkeypatch.setattr(service, "_install_target", _REAL_INSTALLER)
    dist = checkout_install.web / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("old dashboard")
    run, swap = deployment.host.run, service._swap_directory
    staged_paths = []

    def execute(argv, **kwargs):
        if "archive" in argv:
            assert argv[-4:] == ["1" * 40, "web", "looper/components.py", "looper/components.toml"]
        if "ci" in argv or "--outDir" in argv:
            assert deployment.state.running
            assert "drain" not in deployment.events
            assert (dist / "index.html").read_text() == "old dashboard"
            assert (checkout_install.web / "src/app.ts").read_text() == "dashboard source"
            web = Path(argv[argv.index("--prefix") + 1])
            assert web != checkout_install.web
            assert (web / "src/app.ts").read_bytes() == checkout_install.sources["web/src/app.ts"]
            assert (web.parent / "looper/components.py").is_file()
            deployment.events.append("ci" if "ci" in argv else "build")
            deployment.elapsed[0] += 3 if "ci" in argv else 7
        elif "merge" in argv or "sync" in argv:
            assert deployment.state.running == (kind == "WEB_ONLY")
            deployment.events.append("merge" if "merge" in argv else "sync")
            deployment.elapsed[0] += 1
            deployment.scenario.current = target
        result = run(argv, **kwargs)
        if "--outDir" in argv:
            staged_paths.append(Path(argv[-1]))
            target.verification["web"] = components.web_fingerprints(Path(argv[-1]))[1]
        return result

    def publish(staged, destination):
        deployment.events.append("swap")
        expected = components._fingerprint({"web/src/app.ts": checkout_install.sources["web/src/app.ts"]})
        assert (staged / components.WEB_SOURCE_RECORD).read_text().strip() == expected
        swap(staged, destination)

    deployment.host.run = execute
    monkeypatch.setattr(service, "_swap_directory", publish)
    assert cli.main(["service", "upgrade", "--to", "candidate"]) == 0
    actions = [event for event in deployment.events if event in {
        "ci", "build", "stop", "merge", "sync", "swap", "start"}]
    assert actions == (["ci", "build", "merge", "swap"] if kind == "WEB_ONLY" else
                       ["ci", "build", "stop", "merge", "sync", "swap", "start"])
    assert (dist / "index.html").read_text() == "new dashboard"
    assert all(not path.exists() for path in staged_paths)
    data = report(deployment)
    assert data["prepare_seconds"] == 10
    assert data["gap_seconds"] == (0 if kind == "WEB_ONLY" else 2)
    assert data["plan"] == kind


@pytest.mark.parametrize("failure", ["archive", "ci", "build", "missing_index"])
def test_checkout_build_failure_leaves_running_checkout_untouched(
        deployment, checkout_install, monkeypatch, failure):
    deployment.scenario.target = manifest("web", "1.0.1")
    deployment.scenario.target.components["control_plane"] = "b" * 64
    monkeypatch.setattr(service, "_install_target", _REAL_INSTALLER)
    dist = checkout_install.web / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("old dashboard")
    run = deployment.host.run

    def execute(argv, **kwargs):
        deployment.elapsed[0] += 1
        if ((failure == "archive" and "archive" in argv) or (failure == "ci" and "ci" in argv)
                or (failure == "build" and "--outDir" in argv)):
            return subprocess.CompletedProcess(argv, 1, "", "preparation failed")
        result = run(argv, **kwargs)
        if failure == "missing_index" and "--outDir" in argv:
            (Path(argv[-1]) / "index.html").unlink()
        return result

    deployment.host.run = execute
    assert cli.main(["service", "upgrade"]) == 1
    assert deployment.state.running and deployment.state.pid == 123456789
    assert deployment.events == []
    assert not any("merge" in argv or "sync" in argv for argv in checkout_install.commands)
    assert (dist / "index.html").read_text() == "old dashboard"
    assert (checkout_install.web / "src/app.ts").read_text() == "dashboard source"
    assert sorted(path.name for path in checkout_install.web.iterdir()) == ["dist", "src"]
    assert report(deployment)["prepare_seconds"] > 0
    assert report(deployment)["gap_seconds"] == 0
    assert report(deployment)["serving"] is True


@pytest.fixture
def dependency_upgrade(deployment, checkout_install, monkeypatch):
    """A FULL checkout upgrade through the real installer and the real dependency preparation."""
    monkeypatch.setattr(service, "_install_target", _REAL_INSTALLER)
    monkeypatch.setattr(service, "_prepare_checkout_dependencies", _REAL_DEPENDENCY_PREPARATION)
    syncs, order = [], []
    fail = SimpleNamespace(pre=False, post=False, repair=False)
    run = deployment.host.run

    def execute(argv, **kwargs):
        env = kwargs.get("env") or {}
        if argv[:2] == ["uv", "sync"]:
            running = deployment.state.running
            syncs.append(SimpleNamespace(argv=list(argv), env=dict(env), running=running,
                                         project=Path(argv[argv.index("--project") + 1]),
                                         exists=Path(argv[argv.index("--project") + 1], "pyproject.toml").exists()))
            order.append("pre_sync" if running else "post_sync")
            if (running and fail.pre) or (not running and fail.post and env.get("UV_OFFLINE") == "1"
                                          and len(syncs) == 2):
                return subprocess.CompletedProcess(argv, 1, "", "index unreachable")
            if not running and fail.repair and len(syncs) == 3:
                return subprocess.CompletedProcess(argv, 1, "", "repair failed")
            if not running and len(syncs) == 2:
                deployment.scenario.current = deployment.scenario.target
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:5] == ["git", "-C", str(deployment.host.cwd), "reset", "--hard"]:
            order.append("reset")
        if "merge" in argv:
            order.append("merge")
        return run(argv, **kwargs)

    deployment.host.run = execute
    deployment.host.environ = {"PATH": "/usr/bin", "HOME": str(deployment.host.home)}
    return SimpleNamespace(deployment=deployment, syncs=syncs, order=order, fail=fail,
                           commands=checkout_install.commands)


def test_dependencies_install_before_the_drain_and_offline_after_the_stop(dependency_upgrade, tmp_path):
    deployment = dependency_upgrade.deployment
    assert cli.main(["service", "upgrade"]) == 0
    pre, post = dependency_upgrade.syncs
    assert len(dependency_upgrade.syncs) == 2  # one extra sync, no more
    assert dependency_upgrade.order == ["pre_sync", "merge", "post_sync"]
    assert deployment.events.index("drain") < deployment.events.index("stop") < deployment.events.index("install") \
        if "install" in deployment.events else deployment.events.index("drain") < deployment.events.index("stop")
    # Before the drain: the target's archive, a throwaway environment, the caller's environment.
    assert pre.running and pre.exists and pre.project != deployment.host.cwd
    assert pre.env["UV_PROJECT_ENVIRONMENT"] != str(tmp_path / ".venv")
    assert Path(pre.env["UV_PROJECT_ENVIRONMENT"]).parent == pre.project.parent
    assert "UV_OFFLINE" not in pre.env
    assert not pre.project.exists()  # removed afterwards
    assert pre.argv[pre.argv.index("--python") + 1] == deployment.host.executable
    assert pre.argv[pre.argv.index("--extra") + 1] == "test"
    archive = next(argv for argv in dependency_upgrade.commands if "archive" in argv)
    assert ":(exclude)web" in archive and archive[archive.index("--") - 1] == "1" * 40
    # After the stop: the real environment, offline.
    assert not post.running and post.project == deployment.host.cwd
    assert post.env["UV_OFFLINE"] == "1"
    assert post.env["UV_PROJECT_ENVIRONMENT"] == str(tmp_path / ".venv")


def test_dependency_preparation_failure_never_stops_the_service(dependency_upgrade):
    deployment = dependency_upgrade.deployment
    dependency_upgrade.fail.pre = True
    assert cli.main(["service", "upgrade"]) == 1
    assert deployment.events == []
    assert deployment.state.running and deployment.state.pid == 123456789
    assert dependency_upgrade.order == ["pre_sync"]
    assert report(deployment)["serving"] is True


@pytest.mark.parametrize("repair_fails", [False, True])
def test_offline_sync_failure_resets_checkout_and_restarts_the_old_version(
        dependency_upgrade, repair_fails, capsys):
    deployment = dependency_upgrade.deployment
    dependency_upgrade.fail.post = True
    dependency_upgrade.fail.repair = repair_fails
    assert cli.main(["service", "upgrade"]) == 1
    # The checkout goes back before the old version starts; the target is never started.
    assert dependency_upgrade.order == ["pre_sync", "merge", "post_sync", "reset", "post_sync"]
    reset = next(argv for argv in dependency_upgrade.commands if "reset" in argv)
    assert reset[-1] == "1" * 40
    assert deployment.events.count("start") == 1 and deployment.events.index("stop") < deployment.events.index("start")
    assert deployment.events[-1] == "drain_cancel"
    assert deployment.scenario.current.version == "1.0.0"
    assert deployment.state.running
    # The old environment is re-synced offline from the cache.
    assert dependency_upgrade.syncs[2].env["UV_OFFLINE"] == "1" and dependency_upgrade.syncs[2].project == deployment.host.cwd
    error = capsys.readouterr().err
    assert "dependencies failed after the stop" in error and "index unreachable" in error
    assert f"reset to {'1' * 40}" in error
    assert ("unverified" in error) is repair_fails
    assert "looper service restart" not in error
    assert report(deployment)["serving"] is True and "restart_hint" not in report(deployment)


def test_offline_sync_failure_does_not_send_the_operator_to_a_plain_restart(dependency_upgrade, capsys):
    deployment = dependency_upgrade.deployment
    log = deployment.root / "logs/serve.log"
    log.parent.mkdir(parents=True)
    log.write_text("startup output\n")
    dependency_upgrade.fail.post = True

    def status(*args, **kwargs):
        if "stop" not in deployment.events:
            return deployment.responses.status
        deployment.state.running = False
        deployment.state.pid = None
        return None

    deployment.host.get_status = status
    assert cli.main(["service", "upgrade", "--timeout", "1"]) == 1
    data = report(deployment)
    assert data["serving"] is False and "restart_hint" not in data
    assert "looper service restart" not in capsys.readouterr().err


def test_failed_checkout_reset_leaves_the_service_stopped(dependency_upgrade, capsys):
    deployment = dependency_upgrade.deployment
    dependency_upgrade.fail.post = True
    run = deployment.host.run

    def execute(argv, **kwargs):
        if "reset" in argv:
            return subprocess.CompletedProcess(argv, 1, "", "cannot lock ref")
        return run(argv, **kwargs)

    deployment.host.run = execute
    deployment.host.get_status = lambda *args, **kwargs: (
        deployment.responses.status if deployment.state.running else None)
    assert cli.main(["service", "upgrade"]) == 1
    # The checkout is still on the target: the old version must not be started on it.
    assert "start" not in deployment.events and not deployment.state.running
    assert "drain_cancel" not in deployment.events
    error = capsys.readouterr().err
    assert "NOT restarted" in error and "reset --hard" in error and "serving: no" in error
    assert report(deployment)["serving"] is False and "restart_hint" not in report(deployment)


def test_failed_sync_restores_the_local_lock_file(checkout_install, tmp_path):
    lock = checkout_install.host.cwd / "uv.lock"
    lock.write_bytes(b"old lock")
    run, attempts = checkout_install.host.run, []

    def execute(argv, **kwargs):
        if argv[:2] == ["uv", "sync"] and kwargs["env"].get("UV_OFFLINE") == "1" and not attempts:
            attempts.append(argv)
            lock.write_bytes(b"half-written lock")
            return subprocess.CompletedProcess(argv, 1, "", "no matching distribution")
        return run(argv, **kwargs)

    checkout_install.host.run = execute
    with pytest.raises(service._InstallFailed, match="no matching distribution"):
        _REAL_INSTALLER(checkout_install.host, "candidate", wheel=False, build_web=False, dependencies=True,
                        sync_environment=tmp_path / ".venv")
    assert lock.read_bytes() == b"old lock"


def test_upgrade_without_dependency_change_runs_no_sync(deployment, checkout_install, monkeypatch):
    target = manifest("web", "1.0.1")
    deployment.scenario.target = target
    deployment.host.get_index = lambda *args, **kwargs: b"new dashboard"
    monkeypatch.setattr(service, "_install_target", _REAL_INSTALLER)
    monkeypatch.setattr(service, "_prepare_checkout_dependencies", _REAL_DEPENDENCY_PREPARATION)
    target.verification["web"] = "x"
    run = deployment.host.run

    def execute(argv, **kwargs):
        result = run(argv, **kwargs)
        if "--outDir" in argv:
            target.verification["web"] = components.web_fingerprints(Path(argv[-1]))[1]
        if "merge" in argv:
            deployment.scenario.current = target
        return result

    deployment.host.run = execute
    assert cli.main(["service", "upgrade"]) == 0
    assert not any(argv[0] == "uv" for argv in checkout_install.commands)


@pytest.mark.parametrize("build_web", [False, True], ids=["noop", "web_only"])
def test_checkout_live_upgrade_does_not_sync_dependencies(checkout_install, build_web):
    from contextlib import nullcontext

    preparation = (service._prepare_checkout_dashboard(checkout_install.host, "candidate") if build_web
                   else nullcontext(None))
    with preparation as staged:
        _REAL_INSTALLER(checkout_install.host, "candidate", wheel=False, build_web=build_web,
                        dependencies=False, prepared_web=staged)
    assert any(argv[:4] == ["git", "-C", str(checkout_install.host.cwd), "merge"]
               for argv in checkout_install.commands)
    assert not any("sync" in argv for argv in checkout_install.commands)
    assert (checkout_install.web / "dist/index.html").exists() == build_web


def test_full_checkout_sync_retains_test_extra_and_other_installed_packages(checkout_install):
    _REAL_INSTALLER(checkout_install.host, "candidate", wheel=False, build_web=False, dependencies=True)
    sync = next(argv for argv in checkout_install.commands if argv[:2] == ["uv", "sync"])
    assert sync[sync.index("--extra") + 1] == "test"
    assert "--inexact" in sync


def test_checkout_dashboard_build_uses_service_python(checkout_install):
    checkout_install.host.executable = "/service venv/bin/python"
    with service._prepare_checkout_dashboard(checkout_install.host, "candidate"):
        pass
    build = next(argv for argv in checkout_install.commands if "--outDir" in argv)
    assert build[:3] == ["env", "PYTHON=/service venv/bin/python", "npm"]


@pytest.mark.parametrize("path", ["checkout", "wheel"])
def test_upgrade_tools_run_without_python_or_virtualenv_overrides(
        deployment, checkout_install, tmp_path, path):
    host = deployment.host
    host.environ = {"PATH": "/usr/bin", "HOME": str(tmp_path), "PYTHONSAFEPATH": "1", "PYTHONSTARTUP": "x",
                    "VIRTUAL_ENV": str(tmp_path / "other-venv"), "HTTPS_PROXY": "http://proxy.example:3128",
                    "UV_INDEX_URL": "https://mirror.example/simple", "npm_config_registry": "https://mirror.example/npm"}
    if path == "checkout":
        environments = []
        run = host.run

        def record(argv, **kwargs):
            if argv[0] != "git":
                environments.append(kwargs.get("env"))
            return run(argv, **kwargs)

        host.run = record
        with service._prepare_checkout_dashboard(host, "candidate") as staged:
            _REAL_INSTALLER(host, "candidate", wheel=False, build_web=True, dependencies=True,
                            sync_environment=tmp_path / ".venv", prepared_web=staged)
        assert len(environments) == 3  # uv sync, npm ci and npm run build
        assert environments[-1]["UV_PROJECT_ENVIRONMENT"] == str(tmp_path / ".venv")
    else:
        host.environ["PIP_TARGET"] = "/x"
        host.run = lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, wheel_paths(host), "")
        environment = service._wheel_install_environment(host, host.package_root)
        assert "PIP_TARGET" not in environment
        assert environment["PIP_CONFIG_FILE"] == os.devnull
        assert environment["PIP_PREFIX"] == str(tmp_path / ".venv")
        assert environment["UV_NO_CONFIG"] == "true"
        environments = [environment]
    for environment in environments:
        assert environment is not None
        assert not any(name.startswith("PYTHON") for name in environment)
        assert "VIRTUAL_ENV" not in environment
        for name in ("PATH", "HOME", "HTTPS_PROXY", "UV_INDEX_URL", "npm_config_registry"):
            assert environment[name] == host.environ[name]


@pytest.mark.parametrize("existing", [False, True])
def test_dashboard_publication_sets_readable_directory_and_file_modes(tmp_path, existing):
    import stat
    staged, destination = tmp_path / "staged", tmp_path / "dist"
    staged.mkdir(mode=0o700)
    (staged / "assets").mkdir(mode=0o700)
    (staged / "assets/app.js").write_text("script")
    (staged / "assets/app.js").chmod(0o600)
    if existing:
        destination.mkdir(mode=0o755)
    service._swap_directory(staged, destination)
    assert stat.S_IMODE(destination.stat().st_mode) == 0o755
    assert stat.S_IMODE((destination / "assets").stat().st_mode) == 0o755
    assert stat.S_IMODE((destination / "assets/app.js").stat().st_mode) == 0o644


@pytest.mark.parametrize("recovery_serves", [True, False])
def test_failed_start_retries_new_install_and_reports_serving(deployment, recovery_serves, capsys):
    log = deployment.root / "logs/serve.log"
    log.parent.mkdir(parents=True)
    log.write_text("startup output\n")
    failed_at = []

    def status(*args, **kwargs):
        if "stop" not in deployment.events or (recovery_serves and deployment.events.count("start") == 2):
            return deployment.responses.status
        deployment.state.running = False
        deployment.state.pid = None
        deployment.state.last_exit = "status 1"
        failed_at.append(deployment.elapsed[0])
        return None

    deployment.host.get_status = status
    assert cli.main(["service", "upgrade", "--timeout", "1"]) == 1
    assert deployment.events.count("start") == 2
    assert deployment.events.count("install") == 1
    assert deployment.scenario.current is deployment.scenario.target
    data = report(deployment)
    assert data["status"] == "failed"
    assert "exited before answering" in data["error"]
    assert deployment.elapsed[0] == failed_at[0]
    assert data["serving"] is recovery_serves
    assert ("recovery_error" in data) is not recovery_serves
    error_line = capsys.readouterr().err.splitlines()[0]
    assert f"serving: {'yes' if recovery_serves else 'no'}" in error_line
    if recovery_serves:
        assert data["running_code_fingerprint"] == deployment.scenario.target.components["control_plane"]
    else:
        assert data["running_code_fingerprint"] is None
        assert data["running_code_fingerprint_error"]
        assert data["restart_hint"] == "looper service restart"
        assert data["restart_hint"] in error_line


def test_serving_failure_reports_unknown_fingerprint_when_readback_fails(deployment):
    reads = []

    def components_readback(*args, **kwargs):
        reads.append(True)
        if len(reads) == 1:
            return deployment.scenario.current.to_dict()
        raise service.ServiceError("components unavailable")

    deployment.scenario.install_error = True
    deployment.host.get_components = components_readback
    assert cli.main(["service", "upgrade"]) == 1
    data = report(deployment)
    assert data["serving"] is True
    assert data["running_code_fingerprint"] is None
    assert data["running_code_fingerprint_error"] == "components unavailable"


@pytest.mark.parametrize("kind", [UpgradeKind.CONTROL_PLANE, UpgradeKind.FULL])
@pytest.mark.parametrize("turns_timeout", [None, "7"])
def test_upgrade_uses_scope_specific_drain_deadline(deployment, monkeypatch, kind, turns_timeout):
    import looper.upgrade
    monkeypatch.setattr(looper.upgrade, "decide", lambda *args, **kwargs: UpgradePlan(kind, (), ("control_plane",)))
    requests = []
    operation = deployment.host.system_operation

    def record_operation(port, token, name, args, **kwargs):
        if name == "drain":
            requests.append(args)
        return operation(port, token, name, args)

    deployment.host.system_operation = record_operation
    flags = [] if turns_timeout is None else ["--turns-timeout", turns_timeout]
    assert cli.main(["service", "upgrade", "--drain-timeout", "11", *flags]) == 0
    assert requests == [{"scope": "turns" if kind == UpgradeKind.CONTROL_PLANE else "runs",
                         "timeout_seconds": 11}]


@pytest.mark.parametrize("adopted,failures,pending,ended", [
    (1, {}, 0, {}), (0, {"keeper_unreachable": 1}, 0, {}), (0, {}, 1, {}),
    (1, {"keeper_unreachable": 1}, 0, {}), (0, {}, 0, {"keeper_dead": 1}),
    (1, {}, 0, {"no_detach": 1}),
])
def test_control_plane_reports_kept_runs_and_adoption_outcome(deployment, adopted, failures, pending, ended, capsys):
    deployment.responses.status["keepers"] = {"mode": "on", "pending": pending,
        "adopted_at_start": adopted, "failed_after_start": failures, "ended_at_start": ended}
    deployment.statuses[:] = [{"phase": "drained", "waiting": {"runs": [
        {"worker_id": "kept-worker", "role": "worker", "keepable": True}]}}]
    assert cli.main(["service", "upgrade"]) == 0
    data = report(deployment)
    assert data["plan"] == "CONTROL_PLANE"
    assert data["kept_before"] == 1 and data["adopted"] == adopted
    assert data["failed_after_start"] == failures
    assert data["ended_at_start"] == ended
    assert data["cut_turns"] == []
    assert data["interrupted"] == []
    output = capsys.readouterr().out
    if adopted and not failures and not ended:
        assert "alerts" not in data and "warning" not in output.lower()
    else:
        message = f"adopted {adopted} of 1 kept runs"
        assert data["alerts"] == [{"level": "P1", "message": message}]
        assert "warning" in output.lower() and message in output
    if pending:
        assert deployment.elapsed[0] == 330


def test_control_plane_waits_until_adoption_finishes(deployment):
    deployment.responses.status["keepers"] = {"mode": "on", "pending": 1, "adopted_at_start": 0}
    read = deployment.host.get_status
    def status(*args, **kwargs):
        if deployment.elapsed[0] >= 3:
            deployment.responses.status["keepers"].update(pending=0, adopted_at_start=1)
        return read(*args, **kwargs)
    deployment.host.get_status = status
    deployment.statuses[:] = [{"phase": "drained", "waiting": {"runs": [
        {"worker_id": "kept-worker", "role": "worker", "keepable": True}]}}]
    assert cli.main(["service", "upgrade"]) == 0
    assert deployment.elapsed[0] >= 3
    assert report(deployment)["adopted"] == 1
    assert "alerts" not in report(deployment)


def test_control_plane_reconciles_cleanly_finished_runs_without_false_shortfall_alert(deployment, monkeypatch):
    """When 2 keepable runs existed at drain poll, 1 finished cleanly during stop (FINISHING) and 1 detached/adopted,
    reconcile kept_before against the handoff summary so no false P1 shortfall alert fires (#2277)."""
    from looper.agents import kept_dirs

    real_stop = service._stop_for_install

    def stop_with_handoff(*args, **kwargs):
        real_stop(*args, **kwargs)
        kept_dirs.write_handoff(
            deployment.root, epoch=1, detached=["run-2"], finishing=["run-1"], other={},
        )

    monkeypatch.setattr(service, "_stop_for_install", stop_with_handoff)
    deployment.responses.status["keepers"] = {
        "mode": "on", "pending": 0, "adopted_at_start": 1, "failed_after_start": {}, "ended_at_start": {},
    }
    deployment.statuses[:] = [{"phase": "drained", "waiting": {"runs": [
        {"worker_id": "run-1", "role": "worker", "keepable": True},
        {"worker_id": "run-2", "role": "worker", "keepable": True},
    ]}}]
    assert cli.main(["service", "upgrade"]) == 0
    data = report(deployment)
    assert data["kept_before"] == 1
    assert data["adopted"] == 1
    assert data["finished_before_stop"] == 1
    assert "alerts" not in data


def test_control_plane_keeps_shortfall_alert_when_detach_failed(deployment, monkeypatch):
    """If a keepable run failed to detach (other={'busy': ['run-1']}), keep the P1 shortfall alert (#2277)."""
    from looper.agents import kept_dirs

    real_stop = service._stop_for_install

    def stop_with_failed_detach(*args, **kwargs):
        real_stop(*args, **kwargs)
        kept_dirs.write_handoff(
            deployment.root, epoch=1, detached=["run-2"], finishing=[], other={"busy": ["run-1"]},
        )

    monkeypatch.setattr(service, "_stop_for_install", stop_with_failed_detach)
    deployment.responses.status["keepers"] = {
        "mode": "on", "pending": 0, "adopted_at_start": 1, "failed_after_start": {}, "ended_at_start": {},
    }
    deployment.statuses[:] = [{"phase": "drained", "waiting": {"runs": [
        {"worker_id": "run-1", "role": "worker", "keepable": True},
        {"worker_id": "run-2", "role": "worker", "keepable": True},
    ]}}]
    assert cli.main(["service", "upgrade"]) == 0
    data = report(deployment)
    assert data["kept_before"] == 2
    assert data["adopted"] == 1
    assert data["alerts"] == [{"level": "P1", "message": "adopted 1 of 2 kept runs"}]


def test_control_plane_reconciles_finished_before_start_without_false_alert(deployment):
    """If a detached run completed cleanly before the new process scanned kept dirs, do not raise a false P1 alert."""
    deployment.responses.status["keepers"] = {
        "mode": "on", "pending": 0, "adopted_at_start": 1, "finished_before_start": 1,
        "failed_after_start": {}, "ended_at_start": {},
    }
    deployment.statuses[:] = [{"phase": "drained", "waiting": {"runs": [
        {"worker_id": "run-1", "role": "worker", "keepable": True},
        {"worker_id": "run-2", "role": "worker", "keepable": True},
    ]}}]
    assert cli.main(["service", "upgrade"]) == 0
    data = report(deployment)
    assert data["kept_before"] == 2
    assert data["adopted"] == 1
    assert data["finished_before_start"] == 1
    assert "alerts" not in data


def test_control_plane_does_not_double_deduct_finishing_run_when_detached_run_is_lost(deployment, monkeypatch):
    """If 1 run was FINISHING (leaving a completed dir -> finished_before_start=1) and 1 run was DETACHED
    but failed to adopt (adopted=0), handoff already reduced kept_before to 1; do not subtract
    finished_before_start a second time and mask the lost detached run (#2277)."""
    from looper.agents import kept_dirs

    real_stop = service._stop_for_install

    def stop_with_handoff(*args, **kwargs):
        real_stop(*args, **kwargs)
        kept_dirs.write_handoff(
            deployment.root, epoch=1, detached=["run-2"], finishing=["run-1"], other={},
        )

    monkeypatch.setattr(service, "_stop_for_install", stop_with_handoff)
    deployment.responses.status["keepers"] = {
        "mode": "on", "pending": 0, "adopted_at_start": 0, "finished_before_start": 1,
        "failed_after_start": {}, "ended_at_start": {},
    }
    deployment.statuses[:] = [{"phase": "drained", "waiting": {"runs": [
        {"worker_id": "run-1", "role": "worker", "keepable": True},
        {"worker_id": "run-2", "role": "worker", "keepable": True},
    ]}}]
    assert cli.main(["service", "upgrade"]) == 0
    data = report(deployment)
    assert data["kept_before"] == 1
    assert data["adopted"] == 0
    assert data["finished_before_stop"] == 1
    assert data["finished_before_start"] == 1
    assert data["alerts"] == [{"level": "P1", "message": "adopted 0 of 1 kept runs"}]


@pytest.mark.parametrize("non_keepable,server_deadline", [(True, False), (False, False), (False, True)])
def test_control_plane_deadline_depends_on_non_keepable_runs(deployment, non_keepable, server_deadline):
    deployment.responses.status["keepers"] = {"mode": "on", "pending": 0, "adopted_at_start": 1}
    runs = [{"worker_id": "kept-worker", "role": "worker", "keepable": True}]
    if non_keepable:
        runs.append({"worker_id": "plain-worker", "role": "reviewer", "keepable": False})
    deployment.statuses[:] = [{"phase": "draining", "deadline_passed": server_deadline,
                              "waiting": {"runs": runs, "manager_turns": ["manager"],
                                          "planner_turns": ["planner-one", "planner-two"]}}]
    mgr = service.manager(deployment.host, "test")
    plan = UpgradePlan(UpgradeKind.CONTROL_PLANE, (), ("control_plane",))
    service._execute_plan(deployment.host, mgr, port=18841, root=deployment.root,
        log_path=deployment.root / "logs/serve.log", plan=plan, running=manifest(), target=None,
        installer=None, timeout=120, drain_timeout=8, turns_timeout=2, no_force=False)
    data = report(deployment)
    assert data["drain_seconds"] == (8 if non_keepable else 2)
    assert data["cut_turns"] == [{"agent_id": "manager", "role": "manager"},
                                 {"agent_id": "planner-one", "role": "planner"},
                                 {"agent_id": "planner-two", "role": "planner"}]
    assert data["kept_before"] == data["adopted"] == 1
    assert data["interrupted"] == ([{"worker_id": "plain-worker", "role": "reviewer", "reason": "not_keepable"}]
                                   if non_keepable else [])


def test_turns_deadline_applies_when_non_keepable_runs_finish(deployment):
    deployment.responses.status["keepers"] = {"mode": "on", "pending": 0, "adopted_at_start": 1}
    held = {"worker_id": "kept-worker", "role": "worker", "keepable": True}
    deployment.statuses[:] = [
        {"phase": "draining", "waiting": {"runs": [held,
            {"worker_id": "plain-worker", "role": "worker", "keepable": False}]}},
        {"phase": "draining", "waiting": {"runs": [held], "manager_turns": ["manager"]}},
    ]
    mgr = service.manager(deployment.host, "test")
    service._execute_plan(deployment.host, mgr, port=18841, root=deployment.root,
        log_path=deployment.root / "logs/serve.log", plan=UpgradePlan(UpgradeKind.CONTROL_PLANE, (), ()),
        running=manifest(), target=None, installer=None, timeout=120, drain_timeout=8, turns_timeout=2, no_force=False)
    data = report(deployment)
    assert data["drain_seconds"] == 2.5 and data["kept_before"] == 1 and data["interrupted"] == []
    assert data["turns_wait_seconds"] == 2


@pytest.mark.parametrize("run_states,drained_at,drain_timeout,exit_code,drain_seconds,turns_seconds", [
    ([(0, True), (450, False)], 510, 1200, 0, 510, 60),
    ([(0, False)], None, 1200, 1, 180, 180),
    ([(0, True), (450, False)], None, 500, 1, 500, 50),
    ([(0, False), (120, True), (450, False)], 570, 1200, 0, 570, 120),
    ([(0, False), (120, True)], None, 200, 1, 200, 0),
], ids=["slow_run_then_turn", "turns_timeout", "total_timeout", "turns_clock_reset", "run_reappears"])
def test_control_plane_times_only_turns_waiting(
        deployment, run_states, drained_at, drain_timeout, exit_code, drain_seconds, turns_seconds):
    deployment.responses.status["keepers"] = {"mode": "on", "pending": 0, "adopted_at_start": 1}
    operation = deployment.host.system_operation

    def drain_status(port, token, name, args, **kwargs):
        if name not in ("drain", "drain_status"):
            return operation(port, token, name, args)
        deployment.events.append(name)
        now = deployment.elapsed[0]
        non_keepable = next(value for since, value in reversed(run_states) if now >= since)
        runs = [{"worker_id": "kept-worker", "role": "worker", "keepable": True}]
        if non_keepable:
            runs.append({"worker_id": "plain-worker", "role": "worker", "keepable": False})
        drained = drained_at is not None and now >= drained_at
        return {"phase": "drained" if drained else "draining",
                "waiting": {"runs": runs, "manager_turns": [] if drained else ["manager"]}}

    deployment.host.system_operation = drain_status
    assert cli.main(["service", "upgrade", "--no-force", "--turns-timeout", "180",
                     "--drain-timeout", str(drain_timeout)]) == exit_code
    data = report(deployment)
    assert data["plan"] == "CONTROL_PLANE"
    assert data["drain_seconds"] == pytest.approx(drain_seconds)
    assert data["turns_wait_seconds"] == pytest.approx(turns_seconds)
    assert data["interrupted"] == data["cut_turns"] == []
    if exit_code == 0:
        assert data["status"] == "ok"
        assert deployment.events[-3:] == ["stop", "install", "start"]
        assert "drain_cancel" not in deployment.events
    else:
        assert data["status"] == "failed"
        assert "drain deadline passed" in data["error"]
        assert "drain_cancel" in deployment.events
        assert not {"stop", "install", "start"}.intersection(deployment.events)


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf"])
def test_invalid_turns_deadline_refused_before_mutation(deployment, value):
    assert cli.main(["service", "upgrade", "--turns-timeout", value]) == 1
    assert deployment.events == []


@pytest.mark.parametrize("path,blocked,symlink", [
    ("looper/extra module.py", True, False), ("web/src/extra.ts", True, False), ("runners/extra.py", True, False),
    ("web/dist/extra.js", True, False), ("docs/notes.md", False, False), ("looper/ignored.py", False, False),
    ("uv.lock", False, False), ("looper/__pycache__/cache.pyc", False, False), ("looper/extra.pyc", False, False),
    ("web/src/node_modules/extra.ts", False, False), ("web/src/extra.pyc", True, False),
    ("looper/extra.pyc", True, True),
])
def test_checkout_untracked_fingerprinted_files_refused_before_drain(
        deployment, tmp_path, path, blocked, symlink, capsys):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=10)
    (tmp_path / ".gitignore").write_text("looper/ignored.py\n")
    source = tmp_path / path
    source.parent.mkdir(parents=True, exist_ok=True)
    if symlink:
        source.symlink_to("target.py")
    else:
        source.write_text("untracked source")

    probe = deployment.host.run

    def run(argv):
        if argv[0] == deployment.host.executable:
            return probe(argv)
        if "rev-parse" in argv:
            return subprocess.CompletedProcess(argv, 0, "1" * 40, "")
        return subprocess.run(argv, capture_output=True, text=True, timeout=10)

    deployment.host.run = run
    assert cli.main(["service", "upgrade"]) == (1 if blocked else 0)
    if blocked:
        assert deployment.events == []
        assert path in capsys.readouterr().err
    else:
        assert "install" in deployment.events


@pytest.mark.parametrize("enabled", [False, True])
def test_online_backup_preserves_default_steps_and_precedes_drain(deployment, monkeypatch, enabled):
    from looper.agents import db_backup
    from looper.ops_config import OpsConfig

    ops = OpsConfig(deployment.root, deployment.root / "ops/server.toml", database_url="postgresql://test/test")
    service.manager(deployment.host, "test").ops = lambda: ops
    seen = []

    async def backup(config, root, target):
        seen.append((config, root, target))
        deployment.events.append("backup")
        deployment.elapsed[0] += 5
        return root / "backups/online.dump"

    monkeypatch.setattr(db_backup, "online_upgrade_backup", backup, raising=False)
    flags = ["--backup-before-stop"] if enabled else []
    assert cli.main(["service", "upgrade", *flags]) == 0
    steps = ["drain", "drain_status", "stop", "install", "start"]
    assert deployment.events == (["backup"] if enabled else []) + steps
    assert seen == ([(ops, deployment.root, deployment.scenario.target)] if enabled else [])
    data = report(deployment)
    if enabled:
        assert data["online_backup_seconds"] == 5
        assert data["online_backup"].endswith("online.dump")
    else:
        assert "online_backup" not in data and "online_backup_seconds" not in data


@pytest.mark.parametrize("verify_command", [False, True])
def test_online_upgrade_runs_command_backup_from_unit_ops_file(deployment, monkeypatch, verify_command):
    import asyncpg
    from looper import ops_config
    from looper.agents import db_backup

    root = deployment.root
    command = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'PGDMP command archive')"]
    verified = root / "verified"
    verifier = [sys.executable, "-c",
        "import sys; from pathlib import Path; "
        "data = sys.stdin.buffer.read(); "
        f"Path({str(verified)!r}).write_bytes(data); "
        "sys.exit(1) if data != b'PGDMP command archive' else None; "
        "print('1; 1259 100 TABLE public example test\\n2; 0 100 TABLE DATA public example test')"]
    path = root / ops_config.FILE
    body = f'[database]\nurl = "postgresql://test/test"\n[backup]\ncommand = {json.dumps(command)}\n'
    if verify_command:
        body += f'verify_command = {json.dumps(verifier)}\n'
    else:
        # Exercise backup.command's source lookup independently of the verifier's.
        restore = root / "bin/pg_restore"
        restore.parent.mkdir()
        restore.write_text(f'#!{sys.executable}\n' + verifier[-1].replace(
            "sys.stdin.buffer.read()", "Path(sys.argv[-1]).read_bytes()") + '\n')
        restore.chmod(0o755)
        monkeypatch.setenv("PATH", str(restore.parent))
    ops_config.write_private(path, body)
    mgr = service.manager(deployment.host, "test")
    mgr.unit_argv = lambda: service.looper_command(deployment.host.executable) + [
        "serve", "--config", str(path), "--runtime-root", str(root)]
    mgr.ops = lambda: service._Manager.ops(mgr)
    conn = SimpleNamespace(fetchval=AsyncMock(return_value=160004), close=AsyncMock())
    monkeypatch.setattr(asyncpg, "connect", AsyncMock(return_value=conn))
    monkeypatch.setattr(db_backup, "schema_state", AsyncMock(return_value={
        "fingerprint": "a" * 64, "registry_version": 4, "migrations": ["baseline"]}))

    assert cli.main(["service", "upgrade", "--backup-before-stop"]) == 0
    data = report(deployment)
    archive = Path(data["online_backup"])
    assert archive.read_bytes() == verified.read_bytes() == b"PGDMP command archive"
    assert json.loads(archive.with_suffix(".dump.json").read_text())["verified"] is True
    assert data["status"] == "ok"
    assert deployment.events == ["drain", "drain_status", "stop", "install", "start"]


@pytest.mark.parametrize("reason", ["dump failed", "archive verification failed", "schema changed during backup"])
def test_failed_online_backup_never_drains_or_stops(deployment, monkeypatch, capsys, reason):
    from looper.agents import db_backup
    from looper.ops_config import OpsConfig

    service.manager(deployment.host, "test").ops = lambda: OpsConfig(
        deployment.root, deployment.root / "ops/server.toml", database_url="postgresql://test/test")
    backup = AsyncMock(side_effect=db_backup.BackupFailed(reason))
    monkeypatch.setattr(db_backup, "online_upgrade_backup", backup, raising=False)
    assert cli.main(["service", "upgrade", "--backup-before-stop"]) == 1
    assert backup.await_count == 1
    assert deployment.events == []
    assert deployment.state.running
    assert reason in capsys.readouterr().err


@pytest.mark.parametrize("mode", ["dry_run", "noop", "web"])
def test_online_backup_only_runs_for_a_real_restart(deployment, monkeypatch, mode):
    from looper.agents import db_backup

    backup = AsyncMock()
    monkeypatch.setattr(db_backup, "online_upgrade_backup", backup, raising=False)
    if mode == "noop":
        deployment.scenario.target = deployment.scenario.current
        monkeypatch.setattr(service, "_install_target", lambda *args, **kwargs: None)
    elif mode == "web":
        deployment.scenario.target = manifest("web", "1.0.1")
        monkeypatch.setattr(service, "_prepare_checkout_dashboard", lambda *args: nullcontext())

        def install(*args, **kwargs):
            deployment.scenario.current = deployment.scenario.target
            return b"dashboard", "f" * 64

        monkeypatch.setattr(service, "_install_target", install)
        deployment.host.get_index = lambda *args, **kwargs: b"dashboard"
    assert cli.main(["service", "upgrade", "--backup-before-stop", *(["--dry-run"] if mode == "dry_run" else [])]) == 0
    assert backup.await_count == 0
    assert "stop" not in deployment.events and "drain" not in deployment.events


def test_online_backup_missing_ops_file_fails_before_drain(deployment, capsys):
    assert cli.main(["service", "upgrade", "--backup-before-stop"]) == 1
    assert deployment.events == []
    assert deployment.state.running
    assert "ops file" in capsys.readouterr().err


@pytest.mark.parametrize("blocked", [False, True])
def test_online_backup_waits_for_preflight_admission(deployment, monkeypatch, blocked):
    from looper.agents import db_backup
    from looper.ops_config import OpsConfig

    deployment.responses.status["keepers"] = {"mode": "on", "pending": 0}
    service.manager(deployment.host, "test").ops = lambda: OpsConfig(
        deployment.root, deployment.root / "ops/server.toml", database_url="postgresql://test/test")
    operation = deployment.host.system_operation
    observed = []

    def preflight(port, token, name, args, **kwargs):
        if name == "drain_status" and "drain" not in deployment.events:
            deployment.events.append("preflight")
            return {"phase": "serving", "waiting": {"runs": [
                {"worker_id": "busy", "keepable": False}] if blocked else []}}
        return operation(port, token, name, args, **kwargs)

    async def backup(*args):
        observed.append(list(deployment.events))
        return deployment.root / "backups/online.dump"

    deployment.host.system_operation = preflight
    monkeypatch.setattr(db_backup, "online_upgrade_backup", backup, raising=False)
    assert cli.main(["service", "upgrade", "--backup-before-stop", "--no-force", "--preflight-wait", "1"]) == int(blocked)
    assert observed == ([] if blocked else [["preflight"]])
    if blocked:
        assert set(deployment.events) == {"preflight"} and deployment.state.running


_LOCKED = {"anyio": "4.9.0", "httpx": "0.28.1", "typing-extensions": "4.15.0"}
_PYPROJECT = '[project]\nname = "looper"\nversion = "{version}"\ndependencies = ["httpx"]\n' \
             '[project.scripts]\nlooper = "looper.cli:main"\n[tool.setuptools.packages.find]\ninclude = ["looper*"]\n'
_SETUP = "from setuptools import setup\nsetup()\n"
# The tracked tree apart from pyproject.toml: the build files, the package and files the build does not install.
_TREE = {"setup.py": _SETUP, "looper/__init__.py": "", "looper/agents/service.py": "service",
         "looper/skill/looper-skill/SKILL.md": "skill", "docs/guide.md": "guide", "tests/test_service.py": "test"}
_RUNNING_HEAD, _TARGET = "2" * 40, "1" * 40
_INDEX = '{ registry = "https://pypi.org/simple" }'


def _lock(looper="1.0.0", versions=None, sources=None, hashes=None, root_extra=""):
    """A uv lock in its real shape: one registry entry per dependency, then the editable looper root."""
    versions = {**_LOCKED, **(versions or {})}
    text = 'version = 1\nrevision = 3\nrequires-python = ">=3.11"\n'
    for name, version in sorted(versions.items()):
        digest = (hashes or {}).get(name, name[0] * 64)
        text += (f'\n[[package]]\nname = "{name}"\nversion = "{version}"\nsource = {(sources or {}).get(name, _INDEX)}\n'
                 f'wheels = [{{ url = "https://files.example/{name}-{version}.whl", hash = "sha256:{digest}" }}]\n')
    dependencies = ", ".join(f'{{ name = "{name}" }}' for name in sorted(versions))
    return text + (f'\n[[package]]\nname = "looper"\nversion = "{looper}"\nsource = {{ editable = "." }}\n'
                   f"dependencies = [{dependencies}]\n{root_extra}")


def _locked_packages(text):
    import tomllib
    return {(entry["name"], entry["version"]) for entry in tomllib.loads(text)["package"]
            if "registry" in entry.get("source", {})}


def _site(environment):
    return Path(environment) / "lib/python3.11/site-packages"


def _populate(environment, packages):
    site = _site(environment)
    site.mkdir(parents=True, exist_ok=True)
    for name, version in packages.items():
        (site / f"{name.replace('-', '_')}-{version}.dist-info").mkdir(exist_ok=True)


def _installed(environment):
    found = set()
    for record in _site(environment).glob("*.dist-info"):
        name, _, version = record.name[:-len(".dist-info")].rpartition("-")
        found.add((name.replace("_", "-"), version))
    return found


@pytest.fixture
def skip_sync(dependency_upgrade, tmp_path):
    """A dependency-identical upgrade whose live environment already holds the target's lock. The stand-in uv
    answers ``--check`` as uv does: in sync when every locked (name, version) is installed, whatever its hash."""
    deployment = dependency_upgrade.deployment
    live = tmp_path / ".venv"
    case = SimpleNamespace(deployment=deployment, live=live, running_lock=_lock("1.0.0"), target_lock=_lock("1.0.1"),
        running_pyproject=_PYPROJECT.format(version="1.0.0"), target_pyproject=_PYPROJECT.format(version="1.0.1"),
        # The target also edits and adds files inside existing directories: not an input of the editable install.
        running_tree=dict(_TREE), target_tree={**_TREE, "looper/agents/service.py": "target service",
                                                "looper/agents/upgrade_helpers.py": "new module", "docs/guide.md": "new"},
        head=_RUNNING_HEAD, origin={"url": tmp_path.as_uri(), "dir_info": {"editable": True}},
        looper_record=True, syncs=[], check_exit=None, check_raises=None, refresh_fails=False,
        refresh_interrupts=False, install_at_merge=False, during_drain=None, before_refresh=None,
        fail_first_start=False, git=[],
        commands=dependency_upgrade.commands)
    base = deployment.host.run

    def tree(revision):
        """The tracked files at a revision: the running HEAD (also after it moved) or the target."""
        target = revision == _TARGET
        return {**(case.target_tree if target else case.running_tree),
                "pyproject.toml": case.target_pyproject if target else case.running_pyproject}

    def ls_tree(argv):
        files = tree(argv[-1])
        if "-d" in argv:  # every directory, recursively
            return "\n".join(sorted({"/".join(path.split("/")[:depth]) for path in files
                                      for depth in range(1, path.count("/") + 1)}))
        top = {path.split("/")[0]: "/" in path for path in files}
        return "\n".join(f"040000 tree {'d' * 40}\t{name}" if directory else
                         f"100644 blob {hashlib.sha1(files[name].encode()).hexdigest()}\t{name}"
                         for name, directory in sorted(top.items()))

    def execute(argv, **kwargs):
        if argv[:2] == ["git", "-C"]:
            case.git.append(list(argv[3:]))
            if "reset" in argv:
                deployment.scenario.current = manifest()  # the checkout is back on the old version
        if argv[:2] == ["uv", "sync"]:
            env, project = kwargs["env"], Path(argv[argv.index("--project") + 1])
            stage = ("check" if "--check" in argv else "prepare" if project != deployment.host.cwd else
                     "after_start" if "start" in deployment.events else "after_stop")
            case.syncs.append(SimpleNamespace(stage=stage, argv=list(argv), env=dict(env), project=project,
                                              events=list(deployment.events)))
            if stage == "prepare":
                (project / "uv.lock").write_text(case.target_lock)  # the target's resolution
            if stage == "check":
                if case.check_raises is not None:
                    raise case.check_raises
                if case.check_exit is not None:
                    return subprocess.CompletedProcess(argv, case.check_exit, "", "error: unexpected argument")
                lacking = _locked_packages((project / "uv.lock").read_text()) - _installed(env["UV_PROJECT_ENVIRONMENT"])
                if lacking:
                    return subprocess.CompletedProcess(argv, 1, "", "Would install 1 package\n + {}=={}\n"
                        "error: The environment is outdated".format(*sorted(lacking)[0]))
                return subprocess.CompletedProcess(argv, 0, "", "Would make no changes")
            if stage == "after_start" and case.refresh_fails:
                return subprocess.CompletedProcess(argv, 1, "", "refresh failed")
            if stage == "after_start" and case.refresh_interrupts:
                raise SystemExit(128 + signal.SIGTERM)  # what the deployment's signal handler raises
            if any(command[:1] == ["reset"] for command in case.git):
                # The base stand-in treats the second offline sync as the target install. This one
                # re-synced the previous environment after the checkout was reset.
                return subprocess.CompletedProcess(argv, 0, "", "")
        if "merge" in argv:
            deployment.scenario.current = deployment.scenario.target  # the checkout now holds the target's code
            if case.install_at_merge:
                _populate(live, {"late-arrival": "1.0"})
        if argv[3:] == ["rev-parse", "--verify", "HEAD"]:
            return subprocess.CompletedProcess(argv, 0, case.head, "")
        if argv[:4] == ["git", "-C", str(deployment.host.cwd), "show"]:
            revision, _, path = argv[-1].partition(":")
            return subprocess.CompletedProcess(argv, 0, tree(revision)[path], "")
        if "ls-tree" in argv:
            return subprocess.CompletedProcess(argv, 0, ls_tree(argv), "")
        return base(argv, **kwargs)

    operation, components_of, status_of = (deployment.host.system_operation, deployment.host.get_components,
                                           deployment.host.get_status)

    def system_operation(port, token, name, args, **kwargs):
        if name == "drain" and case.during_drain is not None:
            case.during_drain()
        return operation(port, token, name, args, **kwargs)

    def get_components(*args, **kwargs):
        if "start" in deployment.events and case.before_refresh is not None:
            hook, case.before_refresh = case.before_refresh, None
            hook()  # after the start, while the target is verified, before the refresh
        return components_of(*args, **kwargs)

    def get_status(*args, **kwargs):
        if case.fail_first_start and deployment.events.count("start") == 1 and deployment.events.count("stop") == 1:
            deployment.state.running, deployment.state.pid = False, None  # the target exits before answering
            return None
        return status_of(*args, **kwargs)

    deployment.host.system_operation, deployment.host.get_components = system_operation, get_components
    deployment.host.get_status = get_status

    def upgrade(*extra):
        lock = deployment.host.cwd / "uv.lock"
        if case.running_lock is None:
            lock.unlink(missing_ok=True)
        else:
            lock.write_text(case.running_lock)
        if case.looper_record:
            record = _site(live) / "looper-1.0.0.dist-info"
            record.mkdir(parents=True, exist_ok=True)
            if case.origin is not None:
                (record / "direct_url.json").write_text(json.dumps(case.origin))
        return cli.main(["service", "upgrade", *extra])

    deployment.host.run = execute
    _populate(live, dict(_LOCKED, pytest="9.0.0"))
    case.upgrade = upgrade
    return case


def _stages(case):
    return [sync.stage for sync in case.syncs]


def test_identical_dependencies_skip_the_sync_inside_the_outage(skip_sync, capsys):
    deployment = skip_sync.deployment
    assert skip_sync.upgrade() == 0
    # The editable inputs are compared at the HEAD read before the drain and at the target.
    assert ["ls-tree", _RUNNING_HEAD] in skip_sync.git and ["ls-tree", _TARGET] in skip_sync.git
    # Decided before the drain; the target is merged inside the outage; the refresh runs once the service listens.
    assert _stages(skip_sync) == ["prepare", "check", "after_start"]
    prepare, check, refresh = skip_sync.syncs
    assert "drain" not in check.events and "stop" not in check.events
    assert check.project == prepare.project and check.argv[:len(prepare.argv)] == prepare.argv
    assert {"--no-install-project", "--frozen", "--check", "--dry-run"} <= set(check.argv)
    assert check.env["UV_OFFLINE"] == "1" and check.env["UV_PROJECT_ENVIRONMENT"] == str(skip_sync.live)
    assert "merge" in [argv[3] for argv in skip_sync.commands if len(argv) > 3 and argv[:2] == ["git", "-C"]]
    assert deployment.events.index("stop") < deployment.events.index("start")
    assert refresh.env["UV_OFFLINE"] == "1" and refresh.env["UV_PROJECT_ENVIRONMENT"] == str(skip_sync.live)
    data = report(deployment)
    assert data["dependency_sync"].startswith("skipped") and data["editable_refresh"] == "ok"
    assert "alerts" not in data
    assert "dependency sync skipped" in capsys.readouterr().err


@pytest.mark.parametrize("change", [
    "dependency_version", "same_version_new_hash", "same_version_new_source", "root_extras", "path_dependency",
    "no_running_lock", "unparsable_target_lock", "environment_lacks_package", "environment_older_version",
    "check_cannot_run", "looper_not_editable", "looper_other_checkout", "looper_origin_missing",
    "pyproject_scripts", "new_directory", "pyproject_unparsable", "unreadable_live", "installed_after_check",
    "lock_rewritten_during_drain", "lock_removed_during_drain", "head_moved_during_drain", "installed_during_drain",
    "setup_py", "setup_cfg_added", "new_top_level_package", "new_top_level_directory",
    "new_directory_in_another_package", "no_discovery_config", "comparison_raises"])
def test_any_difference_keeps_the_full_sync_after_the_stop(skip_sync, tmp_path, capsys, change):
    site = _site(skip_sync.live)
    lock = skip_sync.deployment.host.cwd / "uv.lock"
    if change == "dependency_version":
        skip_sync.target_lock = _lock("1.0.1", versions={"anyio": "4.10.0"})
    elif change == "same_version_new_hash":  # a rebuilt artifact: uv's own check would call it in sync
        skip_sync.target_lock = _lock("1.0.1", hashes={"httpx": "0" * 64})
    elif change == "same_version_new_source":
        skip_sync.target_lock = _lock("1.0.1", sources={"httpx": '{ registry = "https://mirror.example/simple" }'})
    elif change == "root_extras":
        skip_sync.target_lock = _lock("1.0.1", root_extra='\n[package.optional-dependencies]\nhttp2 = [{ name = "anyio" }]\n')
    elif change == "path_dependency":  # identical in both locks, but a lock does not pin a path's content
        skip_sync.running_lock = _lock("1.0.0", sources={"anyio": '{ path = "vendor/anyio" }'})
        skip_sync.target_lock = _lock("1.0.1", sources={"anyio": '{ path = "vendor/anyio" }'})
    elif change == "no_running_lock":
        skip_sync.running_lock = None
    elif change == "unparsable_target_lock":
        skip_sync.target_lock = "version = 1\n[[package\n"
    elif change == "environment_lacks_package":
        (site / "anyio-4.9.0.dist-info").rmdir()
    elif change == "environment_older_version":
        (site / "httpx-0.28.1.dist-info").rmdir()
        _populate(skip_sync.live, {"httpx": "0.27.0"})
    elif change == "check_cannot_run":
        skip_sync.check_exit = 2
    elif change == "comparison_raises":  # the verdict itself raises; any error keeps the full sync
        skip_sync.check_raises = OSError("unreadable snapshot")
    elif change == "looper_not_editable":
        skip_sync.origin = {"url": tmp_path.as_uri(), "dir_info": {}}
    elif change == "looper_other_checkout":
        skip_sync.origin = {"url": (tmp_path / "elsewhere").as_uri(), "dir_info": {"editable": True}}
    elif change == "looper_origin_missing":
        skip_sync.origin = None
    elif change == "pyproject_scripts":
        skip_sync.target_pyproject += 'loopercli = "looper.loopercli:main"\n'
    elif change == "new_directory":
        skip_sync.target_tree["looper/agents/new_resources/data.json"] = "{}"
    elif change == "lock_rewritten_during_drain":  # e.g. re-locked in the checkout while the service drains
        skip_sync.during_drain = lambda: lock.write_text(_lock("1.0.0", versions={"anyio": "4.10.0"}))
    elif change == "lock_removed_during_drain":
        skip_sync.during_drain = lambda: lock.unlink()
    elif change == "head_moved_during_drain":
        skip_sync.during_drain = lambda: setattr(skip_sync, "head", "3" * 40)
    elif change == "installed_during_drain":
        skip_sync.during_drain = lambda: _populate(skip_sync.live, {"late-arrival": "1.0"})
    elif change == "setup_py":  # a custom build step is a build input
        skip_sync.target_tree["setup.py"] = _SETUP.replace("setup()", "setup(cmdclass={})")
    elif change == "setup_cfg_added":
        skip_sync.target_tree["setup.cfg"] = "[metadata]\nname = looper\n"
    elif change == "new_top_level_package":  # discovered by include = ["looper*"]
        skip_sync.target_tree["looper_extra/__init__.py"] = ""
    elif change == "new_top_level_directory":  # setup.py may discover packages the pyproject does not name
        skip_sync.target_tree["vendor/lib/__init__.py"] = ""
    elif change == "new_directory_in_another_package":  # a second discovered package, not named "looper"
        skip_sync.running_tree["looper_extra/__init__.py"] = skip_sync.target_tree["looper_extra/__init__.py"] = ""
        skip_sync.target_tree["looper_extra/data/table.json"] = "{}"
    elif change == "no_discovery_config":  # automatic discovery: not derived, so not trusted
        skip_sync.running_pyproject = skip_sync.running_pyproject.split("[tool.setuptools")[0]
        skip_sync.target_pyproject = skip_sync.target_pyproject.split("[tool.setuptools")[0]
    elif change == "pyproject_unparsable":
        skip_sync.target_pyproject = "[project\n"
    elif change == "unreadable_live":
        shutil.rmtree(tmp_path / ".venv/lib")
        skip_sync.looper_record = False
    elif change == "installed_after_check":
        skip_sync.install_at_merge = True
    assert skip_sync.upgrade() == 0
    assert _stages(skip_sync)[0] == "prepare" and _stages(skip_sync)[-1] == "after_stop"
    assert skip_sync.syncs[-1].env["UV_OFFLINE"] == "1"
    data = report(skip_sync.deployment)
    assert data["dependency_sync"].startswith("full") and "editable_refresh" not in data
    assert "dependency sync skipped" not in capsys.readouterr().err
    if change.endswith("_during_drain"):  # decided on the pre-drain verdict, rejected after the stop
        assert _stages(skip_sync) == ["prepare", "check", "after_stop"]
        assert data["dependency_sync"].endswith("changed after the check before the drain")


def test_a_failed_editable_refresh_after_the_start_warns_and_keeps_the_upgrade(skip_sync, capsys):
    skip_sync.refresh_fails = True
    assert skip_sync.upgrade() == 0
    assert _stages(skip_sync) == ["prepare", "check", "after_start"]  # looper still imports: no second sync
    data = report(skip_sync.deployment)
    assert data["status"] == "ok" and data["editable_refresh"].startswith("failed")
    assert [alert["level"] for alert in data["alerts"]] == ["P3"]
    captured = capsys.readouterr()
    assert "refresh failed" in captured.err and "warning    P3:" in captured.out


@pytest.mark.parametrize("repaired", [True, False])
def test_a_refresh_that_breaks_the_import_is_synced_again_and_alerts(skip_sync, monkeypatch, capsys, repaired):
    from looper.agents import service as module

    deployment = skip_sync.deployment
    elsewhere = deployment.host.cwd / "site-packages-copy"
    # Imports resolve to the checkout before the refresh, and after the second sync only when it repaired them.
    monkeypatch.setattr(module, "_unit_package_root", lambda host, mgr: host.package_root.resolve() if (
        _stages(skip_sync).count("after_start") == 0 or (repaired and _stages(skip_sync).count("after_start") == 2))
        else elsewhere)
    assert skip_sync.upgrade() == 0
    assert _stages(skip_sync) == ["prepare", "check", "after_start", "after_start"]
    data = report(deployment)
    assert data["status"] == "ok" and "stopped importing" in data["editable_refresh"]
    assert [alert["level"] for alert in data["alerts"]] == (["P2"] if repaired else ["P1"])
    captured = capsys.readouterr()
    assert ("UV_PROJECT_ENVIRONMENT=" in captured.out) is not repaired  # the P1 alert names the repair command


def test_a_target_that_fails_to_start_after_the_skip_rolls_back_to_the_old_version(skip_sync, capsys):
    """A wrong skip that leaves the new version unable to start restores the old checkout and restarts it."""
    deployment = skip_sync.deployment
    skip_sync.fail_first_start = True
    assert skip_sync.upgrade() == 1
    resets = [argv for argv in skip_sync.git if argv[:2] == ["reset", "--hard"]]
    assert resets and resets[-1][-1] == _RUNNING_HEAD
    # The outage left the sync out. Recovery re-syncs the previous environment, then starts the old version.
    assert _stages(skip_sync) == ["prepare", "check", "after_start"]
    repair = skip_sync.syncs[-1]
    assert repair.events.count("start") == 1 and repair.events.count("stop") == 2
    assert repair.env["UV_OFFLINE"] == "1" and repair.project == deployment.host.cwd
    assert (deployment.host.cwd / "uv.lock").read_text() == skip_sync.running_lock
    assert deployment.events.count("start") == 2 and deployment.state.running
    assert deployment.scenario.current.version == "1.0.0"
    data = report(deployment)
    assert data["status"] == "failed" and data["dependency_sync"].startswith("skipped")
    assert data["rollback"] == "old version restored" and data["rolled_back_to"] == _RUNNING_HEAD
    assert data["running_code_fingerprint"] == "a" * 64
    assert "editable_refresh" not in data and "dependency_sync_before_retry" not in data
    assert "--full-sync" in capsys.readouterr().err


def test_dry_run_says_whether_the_outage_will_skip_the_sync(skip_sync, capsys):
    assert skip_sync.upgrade("--dry-run") == 0
    assert "dependency sync would skip:" in capsys.readouterr().out
    assert "drain" not in skip_sync.deployment.events and "stop" not in skip_sync.deployment.events
    assert _stages(skip_sync) == ["prepare", "check"]


def test_dry_run_says_the_outage_will_sync_when_the_lock_changed(skip_sync, capsys):
    skip_sync.target_lock = _lock("1.0.1", versions={"anyio": "4.10.0"})
    assert skip_sync.upgrade("--dry-run") == 0
    output = capsys.readouterr().out
    assert "dependency sync would run:" in output and "differently" in output
    assert "stop" not in skip_sync.deployment.events


def test_dry_run_says_the_outage_will_sync_when_the_check_raises(skip_sync, capsys):
    skip_sync.check_raises = OSError("unreadable snapshot")
    assert skip_sync.upgrade("--dry-run") == 0
    output = capsys.readouterr().out
    assert "dependency sync would run:" in output and "unreadable snapshot" in output
    assert "stop" not in skip_sync.deployment.events


def test_full_sync_forces_the_sync_inside_the_outage(skip_sync, capsys):
    assert skip_sync.upgrade("--full-sync") == 0
    assert _stages(skip_sync) == ["prepare", "check", "after_stop"]
    data = report(skip_sync.deployment)
    assert data["dependency_sync"].startswith("full:") and "--full-sync" in data["dependency_sync"]
    assert "editable_refresh" not in data
    captured = capsys.readouterr()
    assert "dependency sync running" in captured.err
    assert "dependency sync full:" in captured.out


def test_dry_run_with_full_sync_says_the_outage_will_run_without_resolving(skip_sync, capsys):
    assert skip_sync.upgrade("--dry-run", "--full-sync") == 0
    assert "dependency sync would run: --full-sync forces the sync inside the outage" in capsys.readouterr().out
    assert skip_sync.syncs == []
    assert "stop" not in skip_sync.deployment.events


@pytest.mark.parametrize("changed", ["lock", "packages"])
def test_the_refresh_leaves_a_changed_lock_or_environment_alone(skip_sync, capsys, changed):
    lock = skip_sync.deployment.host.cwd / "uv.lock"
    skip_sync.before_refresh = (
        (lambda: lock.write_text(_lock("1.0.0", versions={"anyio": "4.10.0"}))) if changed == "lock"
        else (lambda: _populate(skip_sync.live, {"late-arrival": "1.0"})))
    assert skip_sync.upgrade() == 0
    assert _stages(skip_sync) == ["prepare", "check"]  # no sync while the target serves
    data = report(skip_sync.deployment)
    assert data["status"] == "ok" and data["editable_refresh"].startswith("not run")
    assert ("uv.lock" if changed == "lock" else "installed packages") in data["editable_refresh"]
    assert [alert["level"] for alert in data["alerts"]] == ["P2"]
    assert "UV_PROJECT_ENVIRONMENT=" in capsys.readouterr().out  # the alert names the repair command


@pytest.mark.parametrize("intact", [True, False])
def test_an_interrupted_refresh_still_checks_the_import_and_alerts(skip_sync, monkeypatch, intact):
    from looper.agents import service as module

    deployment = skip_sync.deployment
    skip_sync.refresh_interrupts = True
    monkeypatch.setattr(module, "_unit_package_root", lambda host, mgr: host.package_root.resolve() if (
        intact or "after_start" not in _stages(skip_sync)) else host.cwd / "site-packages-copy")
    with pytest.raises(SystemExit):
        skip_sync.upgrade()
    assert _stages(skip_sync) == ["prepare", "check", "after_start"]
    data = report(deployment)
    assert data["editable_refresh"] == "interrupted"
    assert [alert["level"] for alert in data["alerts"]] == (["P3"] if intact else ["P1"])
    assert intact or "UV_PROJECT_ENVIRONMENT=" in data["alerts"][0]["message"]


def test_the_failure_report_says_which_sync_path_ran(dependency_upgrade):
    dependency_upgrade.fail.post = True
    assert cli.main(["service", "upgrade"]) == 1
    data = report(dependency_upgrade.deployment)
    assert data["status"] == "failed" and data["dependency_sync"].startswith("full: ")


def test_this_repositorys_build_config_is_one_the_decision_derives():
    """Otherwise the exact match never holds and every upgrade keeps the full sync."""
    from looper.agents import service as module

    root = Path(module.__file__).resolve().parents[2]
    pyproject = module._pyproject_fingerprint((root / "pyproject.toml").read_text())
    directories = ["looper", "looper/agents", "looper_extra", "tests", "web/src", "docs/looper"]
    assert module._discovered_directories(pyproject, directories) == {"looper", "looper/agents", "looper_extra"}


def test_a_version_only_change_is_neither_a_pyproject_nor_a_lock_change():
    from looper.agents import service as module

    assert module._pyproject_fingerprint(_PYPROJECT.format(version="1.0.0")) == \
        module._pyproject_fingerprint(_PYPROJECT.format(version="9.9.9"))
    assert module._pyproject_fingerprint(_PYPROJECT.format(version="1.0.0")) != \
        module._pyproject_fingerprint(_PYPROJECT.format(version="1.0.0").replace("httpx", "httpx>=1"))
    assert module._lock_resolution(_lock("1.0.0")) == module._lock_resolution(_lock("9.9.9")) is not None
    assert module._lock_resolution(_lock("1.0.0")) != module._lock_resolution(_lock("1.0.0", hashes={"anyio": "0" * 64}))
    assert module._lock_resolution(_lock("1.0.0").replace('source = { editable = "." }', 'source = { virtual = "." }')) \
        is None


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not on PATH")
def test_the_check_command_is_uvs_offline_in_sync_verdict_and_changes_nothing(tmp_path):
    """The real uv: exit 1 while a locked dependency is missing, 0 once it is installed; offline; nothing installed."""
    from looper.agents import service as module

    environment, project = tmp_path / "venv", tmp_path / "project"
    env = {**{name: value for name, value in shell_environment().items() if name != "VIRTUAL_ENV"}, "UV_OFFLINE": "1"}
    # Like the service's environment, created by uv (uv would replace an environment it does not recognize).
    subprocess.run(["uv", "venv", "-q", "--no-project", "--python", sys.executable, str(environment)], env=env,
                   check=True, timeout=60)
    project.mkdir()
    (project / "pyproject.toml").write_text('[project]\nname = "looper"\nversion = "1.0.1"\nrequires-python = ">=3.11"\n'
        'dependencies = ["contract-probe==1.0"]\n[project.optional-dependencies]\ntest = []\n')
    (project / "uv.lock").write_text(
        'version = 1\nrevision = 3\nrequires-python = ">=3.11"\n\n[[package]]\nname = "contract-probe"\n'
        f'version = "1.0"\nsource = {_INDEX}\nwheels = [{{ url = "https://files.example/contract_probe-1.0-py3-none-any.whl", '
        f'hash = "sha256:{"a" * 64}", size = 1 }}]\n\n[[package]]\nname = "looper"\nversion = "1.0.1"\n'
        'source = { editable = "." }\ndependencies = [{ name = "contract-probe" }]\n\n[package.metadata]\n'
        'requires-dist = [{ name = "contract-probe", specifier = "==1.0" }]\nprovides-extras = ["test"]\n')
    python = environment / "bin/python"
    host = SimpleNamespace(executable=str(python if python.exists() else environment / "Scripts/python.exe"))
    env["UV_PROJECT_ENVIRONMENT"] = str(environment)
    site = next(environment.glob("lib/python*/site-packages"))
    before = sorted(path.name for path in site.iterdir())

    def check():
        return subprocess.run(module._sync_check_command(host, project), env=env, capture_output=True, text=True,
                              timeout=60)

    missing = check()
    assert missing.returncode == 1 and "+ contract-probe==1.0" in missing.stderr, missing.stderr
    assert "replace" not in missing.stderr, missing.stderr  # out of sync because of the package, not the interpreter
    assert sorted(path.name for path in site.iterdir()) == before
    record = site / "contract_probe-1.0.dist-info"
    record.mkdir()
    (record / "METADATA").write_text("Metadata-Version: 2.1\nName: contract-probe\nVersion: 1.0\n")
    present = check()
    assert present.returncode == 0, present.stderr


def test_control_plane_drain_runs_waits_for_keepable_runs_without_turns_cutoff(deployment, monkeypatch):
    deployment.responses.status["keepers"] = {"mode": "on", "pending": 1, "adopted_at_start": 0}
    requests = []
    operation = deployment.host.system_operation

    def drain_ops(port, token, name, args, **kwargs):
        if name == "drain":
            requests.append(args)
        if name in ("drain", "drain_status"):
            deployment.events.append(name)
            drained = deployment.elapsed[0] >= 5
            runs = [] if drained else [
                {"worker_id": "kept-worker", "role": "worker", "keepable": True,
                 "since": "2026-01-01T00:00:00+00:00"}]
            return {"phase": "drained" if drained else "draining",
                    "waiting": {"runs": runs, "manager_turns": [] if drained else ["manager"]}}
        return operation(port, token, name, args, **kwargs)

    deployment.host.system_operation = drain_ops
    assert cli.main(["service", "upgrade", "--drain-runs", "--drain-timeout", "20", "--turns-timeout", "2"]) == 0
    assert requests == [{"scope": "runs", "timeout_seconds": 20}]
    data = report(deployment)
    assert data["plan"] == "CONTROL_PLANE"
    assert data["drain_scope"] == "runs"
    assert data["drain_seconds"] == pytest.approx(5)
    assert data["turns_wait_seconds"] == 0.0
    assert data["kept_before"] == 0
    assert data["adopted"] == 0
    assert data["interrupted"] == []
    assert data["cut_turns"] == []
    assert "alerts" not in data
    assert deployment.events[-3:] == ["stop", "install", "start"]
    assert deployment.elapsed[0] < 30  # no 330 s keeper-adoption wait after a runs drain


@pytest.mark.parametrize("no_force", [True, False])
def test_control_plane_drain_runs_deadline_includes_keepable_runs_and_cancels_on_no_force(
        deployment, monkeypatch, capsys, no_force):
    monkeypatch.setattr(service, "_DRAIN_SUMMARY_SECONDS", 1)
    deployment.responses.status["keepers"] = {"mode": "on", "pending": 0}
    kept = {"worker_id": "kept-worker", "role": "worker", "keepable": True,
            "since": "2026-01-01T00:00:00+00:00"}
    deployment.statuses[:] = [
        {"phase": "draining", "deadline_passed": False, "waiting": {
            "runs": [kept], "manager_turns": ["manager"], "planner_turns": ["planner-task"],
            "gates": 0, "waits": 0, "consults": 0, "starting": 0}},
        {"phase": "draining", "deadline_passed": False, "waiting": {
            "runs": [kept], "manager_turns": ["manager"], "planner_turns": ["planner-task"],
            "gates": 0, "waits": 0, "consults": 0, "starting": 0}},
        {"phase": "draining", "deadline_passed": False, "waiting": {
            "runs": [kept], "manager_turns": ["manager"], "planner_turns": ["planner-task"],
            "gates": 0, "waits": 0, "consults": 0, "starting": 0}},
        {"phase": "draining", "deadline_passed": False, "waiting": {
            "runs": [kept], "manager_turns": ["manager"], "planner_turns": ["planner-task"],
            "gates": 0, "waits": 0, "consults": 0, "starting": 0}},
        {"phase": "draining", "deadline_passed": True, "waiting": {
            "runs": [kept], "manager_turns": ["manager"], "planner_turns": ["planner-task"],
            "gates": 0, "waits": 0, "consults": 0, "starting": 0}},
    ]
    flags = ["--drain-runs", "--drain-timeout", "2", "--turns-timeout", "1", *(["--no-force"] if no_force else [])]
    assert cli.main(["service", "upgrade", *flags]) == int(no_force)
    data = report(deployment)
    assert data["plan"] == "CONTROL_PLANE"
    assert data["drain_scope"] == "runs"
    assert data["kept_before"] == 0
    assert data["turns_wait_seconds"] == 0.0
    err = capsys.readouterr().err
    progress = [line for line in err.splitlines() if line.startswith("drain waiting")]
    assert progress and all("keepable_runs" in line and "kept-worker" in line for line in progress)
    if no_force:
        assert data["status"] == "failed"
        assert data["blockers"]["keepable_runs"] == [kept]
        assert "drain_cancel" in deployment.events and "stop" not in deployment.events
    else:
        assert data["status"] == "ok"
        assert data["interrupted"] == [{"worker_id": "kept-worker", "role": "worker", "reason": "deadline"}]
        assert data["cut_turns"] == [{"agent_id": "manager", "role": "manager"},
                                     {"agent_id": "planner-task", "role": "planner"}]
        assert deployment.events[-3:] == ["stop", "install", "start"]


def test_control_plane_drain_runs_dry_run_previews_runs_scope_and_active_runs(deployment, capsys):
    deployment.responses.status["keepers"] = {"mode": "on", "pending": 0}
    deployment.responses.status["drain"] = {"phase": "serving", "waiting": {"runs": [
        {"worker_id": "kept-worker", "task_id": "t-1", "step": "s1", "role": "worker",
         "keepable": True, "since": "2026-01-01T00:00:00+00:00"}]}}
    assert cli.main(["service", "upgrade", "--dry-run", "--drain-runs"]) == 0
    out = capsys.readouterr().out
    assert "plan       CONTROL_PLANE" in out
    assert "drain      runs (wait for all active runs before stopping)" in out
    assert 'run        task="t-1" step="s1" role="worker"' in out
    assert "total      1" in out
    assert deployment.events == []

    # Default dry-run without --drain-runs keeps existing CONTROL_PLANE output unchanged.
    assert cli.main(["service", "upgrade", "--dry-run"]) == 0
    default_out = capsys.readouterr().out
    assert "plan       CONTROL_PLANE" in default_out
    assert "drain      runs" not in default_out
    assert "total      1" not in default_out
