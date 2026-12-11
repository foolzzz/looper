"""Detecting a database that runs in Docker when ``looper service`` cannot reach it.

The probe is exercised against a stand-in ``docker`` executable on PATH (a small Python script),
never the real Docker: one whose ``info`` fails, one that lists containers, and a PATH with no
``docker`` at all. Nothing here starts a container.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from looper import ops_config
from looper.agents import attention, service
from looper.cli import main

UID = 501
LABEL = "com.looper.serve.docker.test"
LOCAL_URL = "postgresql://postgres:s3cret@127.0.0.1:5432/loopx"
IPV6_URL = "postgresql://postgres:s3cret@[::1]:5432/loopx"
REMOTE_URL = "postgresql://postgres:s3cret@db.example.com:5432/loopx"
DOCKER_BACKUP = ("docker", "exec", "pg", "pg_dump", "--format=custom", "-U", "{user}", "{dbname}")
DOCKER_VERIFY = ("docker", "exec", "-i", "pg", "pg_restore", "--list")


def _write_docker(bin_dir: Path, *, info_rc: int = 0, containers: list[list] | None = None,
                  sleep_seconds: float = 0.0, ps_sleep_seconds: float = 0.0,
                  calls_file: Path | None = None) -> Path:
    """Write an executable stand-in ``docker`` that answers ``info`` and filtered ``ps`` from baked state."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "docker"
    script.write_text(
        "#!" + sys.executable + "\n"
        "import sys, time\n"
        f"INFO_RC = {info_rc!r}\n"
        f"CONTAINERS = {containers!r}\n"
        f"SLEEP_SECONDS = {sleep_seconds!r}\n"
        f"PS_SLEEP_SECONDS = {ps_sleep_seconds!r}\n"
        f"CALLS_FILE = {str(calls_file) if calls_file is not None else None!r}\n"
        "args = sys.argv[1:]\n"
        "if CALLS_FILE and args:\n"
        "    open(CALLS_FILE, 'a').write(' '.join(args) + '\\n')\n"
        "if args and args[0] == 'info':\n"
        "    if SLEEP_SECONDS:\n"
        "        time.sleep(SLEEP_SECONDS)\n"
        "    sys.exit(INFO_RC)\n"
        "if args and args[0] == 'ps':\n"
        "    if PS_SLEEP_SECONDS:\n"
        "        time.sleep(PS_SLEEP_SECONDS)\n"
        "    names = []\n"
        "    filters = [args[i + 1] for i, word in enumerate(args) if word == '--filter']\n"
        "    for clause in filters:\n"
        "        key, _, value = clause.partition('=')\n"
        "        if key == 'name':\n"
        "            names = [name for name, _ in CONTAINERS if name == value]\n"
        "        elif key == 'publish':\n"
        "            names = [name for name, port in CONTAINERS if port is not None and str(port) == value]\n"
        "    sys.stdout.write('\\n'.join(names) + ('\\n' if names else ''))\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n"
    )
    script.chmod(0o755)
    return script


def _no_run(argv):
    raise AssertionError(f"the Docker probe must not use host.run ({argv})")


def _host(tmp_path: Path, bin_dir: Path | None, *, system: str = "Darwin") -> service.Host:
    environ = {"HOME": str(tmp_path / "home")}
    if bin_dir is not None:
        environ["PATH"] = str(bin_dir)
    return service.Host(system=system, home=tmp_path / "home", uid=UID, environ=environ,
                        executable=sys.executable, cwd=tmp_path, run=_no_run,
                        get_status=lambda *a, **k: None)


def _ops(tmp_path: Path, *, url: str = LOCAL_URL, backup: tuple[str, ...] = ()) -> ops_config.OpsConfig:
    return ops_config.OpsConfig(runtime_root=tmp_path, path=tmp_path / "ops" / "server.toml",
                                database_url=url, backup_command=backup)


def test_container_name_parses_exec_with_and_without_flags() -> None:
    assert service._docker_container_name(DOCKER_BACKUP) == "pg"
    assert service._docker_container_name(DOCKER_VERIFY) == "pg"
    assert service._docker_container_name(("/usr/local/bin/docker", "exec", "pg")) == "pg"
    assert service._docker_container_name(("pg_dump", "-U", "looper")) is None
    assert service._docker_container_name(("docker", "logs", "pg")) is None
    assert service._docker_container_name(()) is None


def test_not_applicable_for_a_remote_host_makes_no_docker_call(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    calls = tmp_path / "calls.log"
    _write_docker(bin_dir, containers=[["pg", 5432]], calls_file=calls)
    host = _host(tmp_path, bin_dir)

    assert service.docker_state(host, _ops(tmp_path, url=REMOTE_URL)) is service.DockerState.NOT_APPLICABLE
    assert not calls.exists()  # applicability is decided from config; no Docker CLI is invoked


def test_not_applicable_for_local_database_without_docker_cli_or_backup(tmp_path: Path) -> None:
    bin_dir = tmp_path / "empty-bin"
    bin_dir.mkdir()
    host = _host(tmp_path, bin_dir)

    assert service.docker_state(host, _ops(tmp_path)) is service.DockerState.NOT_APPLICABLE
    assert service.docker_status_line(host, _ops(tmp_path)) is None


@pytest.mark.parametrize("url", [LOCAL_URL, IPV6_URL])
def test_docker_not_running_when_info_fails(tmp_path: Path, url: str) -> None:
    bin_dir = tmp_path / "bin"
    _write_docker(bin_dir, info_rc=1)
    host = _host(tmp_path, bin_dir)

    assert service.docker_state(host, _ops(tmp_path, url=url, backup=DOCKER_BACKUP)) \
        is service.DockerState.DOCKER_NOT_RUNNING


def test_docker_not_running_when_cli_is_missing_but_backup_uses_docker(tmp_path: Path) -> None:
    bin_dir = tmp_path / "no-docker"
    bin_dir.mkdir()
    host = _host(tmp_path, bin_dir)

    assert service.docker_state(host, _ops(tmp_path, backup=DOCKER_BACKUP)) \
        is service.DockerState.DOCKER_NOT_RUNNING


def test_container_not_running_when_neither_name_nor_port_is_listed(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    _write_docker(bin_dir, info_rc=0, containers=[["unrelated", None]])
    host = _host(tmp_path, bin_dir)

    assert service.docker_state(host, _ops(tmp_path, backup=DOCKER_BACKUP)) \
        is service.DockerState.CONTAINER_NOT_RUNNING


def test_running_when_the_named_container_is_listed(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    _write_docker(bin_dir, info_rc=0, containers=[["web", None], ["pg", 5432]])
    host = _host(tmp_path, bin_dir)

    assert service.docker_state(host, _ops(tmp_path, backup=DOCKER_BACKUP)) is service.DockerState.RUNNING


def test_running_by_published_port_when_only_the_cli_signals_docker(tmp_path: Path) -> None:
    # No docker backup command: a docker CLI on PATH plus the loopback URL's published port is the signal.
    bin_dir = tmp_path / "bin"
    _write_docker(bin_dir, info_rc=0, containers=[["pg", 5432]])
    host = _host(tmp_path, bin_dir)

    assert service.docker_state(host, _ops(tmp_path)) is service.DockerState.RUNNING


def test_published_port_matches_when_the_named_container_is_gone(tmp_path: Path) -> None:
    # The backup names an old container, but a container publishing the database port is up.
    bin_dir = tmp_path / "bin"
    _write_docker(bin_dir, info_rc=0, containers=[["replacement", 5432]])
    host = _host(tmp_path, bin_dir)

    assert service.docker_state(host, _ops(tmp_path, backup=DOCKER_BACKUP)) is service.DockerState.RUNNING


def test_info_timeout_is_bounded_and_reports_docker_not_running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "bin"
    _write_docker(bin_dir, info_rc=0, sleep_seconds=30.0)
    host = _host(tmp_path, bin_dir)
    monkeypatch.setattr(service, "_DOCKER_INFO_TIMEOUT_SECONDS", 0.2)

    started = time.monotonic()
    state = service.docker_state(host, _ops(tmp_path, backup=DOCKER_BACKUP))
    elapsed = time.monotonic() - started

    assert state is service.DockerState.DOCKER_NOT_RUNNING
    assert elapsed < 2.0  # the real bound stays 3 s; the test shrinks it so the timeout path is fast


def test_status_line_wording_for_each_down_state(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    _write_docker(bin_dir, info_rc=1)
    host = _host(tmp_path, bin_dir)

    line = service.docker_status_line(host, _ops(tmp_path, backup=DOCKER_BACKUP))
    assert line == ("the database runs in Docker and Docker is not running — start Docker Desktop "
                    "(and enable 'Start Docker Desktop when you sign in')")

    _write_docker(bin_dir, info_rc=0, containers=[["unrelated", None]])
    named = service.docker_status_line(host, _ops(tmp_path, backup=DOCKER_BACKUP))
    assert named is not None and "container 'pg' and it is not running" in named
    assert "Start Docker Desktop when you sign in" in named

    # No backup command to name a container: the generic variant.
    generic = service.docker_status_line(host, _ops(tmp_path))
    assert generic is not None and "the database's Docker container is not running" in generic

    _write_docker(bin_dir, info_rc=0, containers=[["pg", 5432]])
    assert service.docker_status_line(host, _ops(tmp_path, backup=DOCKER_BACKUP)) is None


def test_install_note_is_macos_only_and_docker_hosted_only(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    _write_docker(bin_dir, info_rc=0, containers=[["pg", 5432]])

    darwin = _host(tmp_path, bin_dir, system="Darwin")
    note = service.docker_install_note(darwin, _ops(tmp_path, backup=DOCKER_BACKUP))
    assert note is not None and "Start Docker Desktop when you sign in" in note

    linux = _host(tmp_path, bin_dir, system="Linux")
    assert service.docker_install_note(linux, _ops(tmp_path, backup=DOCKER_BACKUP)) is None

    assert service.docker_install_note(darwin, _ops(tmp_path, url=REMOTE_URL, backup=DOCKER_BACKUP)) is None
    empty_bin = tmp_path / "empty"
    empty_bin.mkdir()
    assert service.docker_install_note(_host(tmp_path, empty_bin), _ops(tmp_path)) is None


def _install_launchd_unit(host: service.Host, tmp_path: Path, ops_text: str) -> Path:
    root = tmp_path / "runtime"
    ops_path = root / ops_config.FILE
    ops_path.parent.mkdir(parents=True, mode=0o700)
    ops_path.parent.chmod(0o700)
    ops_path.write_text(ops_text)
    ops_path.chmod(0o600)
    mgr = service.Launchd(host, LABEL)
    spec = service.build_spec(host, label=LABEL, port=9876, runtime_root=root, config=ops_path)
    service.write_private(mgr.unit_path, service.render_plist(spec))
    return ops_path


def _fake_launchctl(argv):
    argv = list(argv)
    if argv[:2] == ["launchctl", "print"]:
        return subprocess.CompletedProcess(argv, 113, "", 'Could not find service\n')
    raise AssertionError(f"unexpected launchctl call {argv}")


def test_service_status_prints_the_docker_hint_when_down(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    _write_docker(bin_dir, info_rc=1)
    host = _host(tmp_path, bin_dir)
    host.run = _fake_launchctl
    ops_text = (f'[database]\nurl = "{LOCAL_URL}"\n[server]\nport = 9876\n[backup]\n'
                'command = ["docker", "exec", "pg", "pg_dump", "{user}", "{dbname}"]\n')
    _install_launchd_unit(host, tmp_path, ops_text)

    code, report = service.status(host, label=LABEL)
    assert code == 1
    assert "docker     the database runs in Docker and Docker is not running — start Docker Desktop" in report


def test_service_status_omits_the_hint_when_the_container_is_running(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    _write_docker(bin_dir, info_rc=0, containers=[["pg", 5432]])
    host = _host(tmp_path, bin_dir)
    host.run = _fake_launchctl
    ops_text = (f'[database]\nurl = "{LOCAL_URL}"\n[server]\nport = 9876\n[backup]\n'
                'command = ["docker", "exec", "pg", "pg_dump", "{user}", "{dbname}"]\n')
    _install_launchd_unit(host, tmp_path, ops_text)

    code, report = service.status(host, label=LABEL)
    assert code == 1  # the service itself still does not answer
    assert "docker     " not in report


def test_service_status_is_unchanged_for_a_non_docker_database(tmp_path: Path) -> None:
    bin_dir = tmp_path / "no-docker"
    bin_dir.mkdir()
    host = _host(tmp_path, bin_dir)
    host.run = _fake_launchctl
    ops_text = f'[database]\nurl = "{LOCAL_URL}"\n[server]\nport = 9876\n'
    _install_launchd_unit(host, tmp_path, ops_text)

    code, report = service.status(host, label=LABEL)
    assert code == 1 and "docker     " not in report


def _running_launchctl(argv):
    argv = list(argv)
    if argv[:2] == ["launchctl", "print"]:
        return subprocess.CompletedProcess(argv, 0, "\tstate = running\n\tpid = 4321\n", "")
    raise AssertionError(f"unexpected launchctl call {argv}")


def _answer(*checks: dict) -> dict:
    """A system/status body (the already-unwrapped ``result``) carrying the given typed checks."""
    return {"status": "running", "tasks": {"total": 2, "running": 0}, "checks": list(checks)}


_DATABASE_CHECK_FAIL = {"id": "database", "label": "PostgreSQL", "status": "fail",
                        "detail": "cannot connect", "fix": "start PostgreSQL"}
_DATABASE_CHECK_OK = {"id": "database", "label": "PostgreSQL", "status": "ok", "detail": "localhost:5432"}
_OTHER_CHECK_FAIL = {"id": "claude_login", "label": "Claude login", "status": "fail", "detail": "not logged in"}


def _running_host(tmp_path: Path, bin_dir: Path, answer: dict | None) -> service.Host:
    host = _host(tmp_path, bin_dir)
    host.run = _running_launchctl
    host.get_status = lambda *a, **k: answer
    return host


def _docker_backup_ops_text() -> str:
    return (f'[database]\nurl = "{LOCAL_URL}"\n[server]\nport = 9876\n[backup]\n'
            'command = ["docker", "exec", "pg", "pg_dump", "{user}", "{dbname}"]\n')


@pytest.mark.parametrize("check_status,acknowledged", [("fail", False), ("warn", False), ("warn", True)],
                         ids=["failure", "warning", "previously-acknowledged-warning"])
def test_service_status_grades_checks_by_severity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    check_status: str, acknowledged: bool,
) -> None:
    bin_dir = tmp_path / "bin"
    _write_docker(bin_dir, info_rc=1)
    check = {"id": "lark_catchup:channel-lark:record:r1", "label": "Lark catch-up (stale)",
             "status": check_status, "detail": "A catch-up window expired", "fix": "Review the skipped window"}

    async def active(*, kinds: list[str]) -> list[dict]:
        return [{"item_key": check["id"], "acked_at": datetime.now(timezone.utc),
                 "fingerprint": {"detail": check["detail"]}}] if acknowledged else []

    monkeypatch.setattr(attention.db_acks, "active", active)
    settled = asyncio.run(attention.settle_catchup_checks([check]))
    host = _running_host(tmp_path, bin_dir, _answer(*settled))
    _install_launchd_unit(host, tmp_path, _docker_backup_ops_text())
    monkeypatch.setattr(service.Host, "current", lambda: host)

    assert main(["service", "status", "--label", LABEL]) == 0
    fields = dict(line.split(maxsplit=1) for line in capsys.readouterr().out.splitlines())
    _, *checks = fields["api"].split("; ")
    sections = dict(section.split(": ", 1) for section in checks)

    if check_status == "fail":
        assert sections == {"check problems": check["label"]}
        assert "docker" in fields
    else:
        assert sections == {"check warnings": check["label"]}
        assert "docker" not in fields


def test_service_status_running_healthy_omits_the_hint(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    _write_docker(bin_dir, info_rc=0, containers=[["pg", 5432]])
    host = _running_host(tmp_path, bin_dir, _answer(_DATABASE_CHECK_OK))
    _install_launchd_unit(host, tmp_path, _docker_backup_ops_text())

    code, report = service.status(host, label=LABEL)

    assert code == 0 and "docker     " not in report


def test_service_status_degraded_without_a_docker_database_is_unchanged(tmp_path: Path) -> None:
    bin_dir = tmp_path / "no-docker"
    bin_dir.mkdir()
    host = _running_host(tmp_path, bin_dir, _answer(_DATABASE_CHECK_FAIL))
    _install_launchd_unit(host, tmp_path, f'[database]\nurl = "{LOCAL_URL}"\n[server]\nport = 9876\n')

    code, report = service.status(host, label=LABEL)

    assert code == 0 and "docker     " not in report


def test_service_status_degraded_but_the_container_is_running_omits_the_hint(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    _write_docker(bin_dir, info_rc=0, containers=[["pg", 5432]])
    host = _running_host(tmp_path, bin_dir, _answer(_OTHER_CHECK_FAIL))
    _install_launchd_unit(host, tmp_path, _docker_backup_ops_text())

    code, report = service.status(host, label=LABEL)

    assert code == 0 and "check problems: Claude login" in report and "docker     " not in report


def test_ps_timeout_is_bounded_and_reports_container_not_running(tmp_path: Path,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "bin"
    _write_docker(bin_dir, info_rc=0, containers=[["pg", 5432]], ps_sleep_seconds=30.0)
    host = _host(tmp_path, bin_dir)
    monkeypatch.setattr(service, "_DOCKER_PS_TIMEOUT_SECONDS", 0.2)

    started = time.monotonic()
    state = service.docker_state(host, _ops(tmp_path, backup=DOCKER_BACKUP))
    elapsed = time.monotonic() - started

    assert state is service.DockerState.CONTAINER_NOT_RUNNING
    assert elapsed < 2.0  # the real bound stays 3 s; the test shrinks it so the timeout path is fast


def test_docker_probe_timeouts_cannot_silently_grow() -> None:
    # The monkeypatched timeout tests shrink the constants; pin the shipped bounds so a quiet enlargement is caught.
    assert service._DOCKER_INFO_TIMEOUT_SECONDS <= 3.0
    assert service._DOCKER_PS_TIMEOUT_SECONDS <= 5.0
