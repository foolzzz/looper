"""An upgrade or rollback refuses before stopping anything when the target cannot read the service's ops file."""

from __future__ import annotations

import io
import json
import subprocess
import tarfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from looper import cli, components
from looper.agents import operator_auth, service
from looper.components import Manifest
from looper.ops_config import OpsConfig

REPO_ROOT = Path(__file__).resolve().parents[1]
TAG = "v2.15.53"  # a release whose [manager] section does not exist yet


def _tag_present() -> bool:
    return subprocess.run(["git", "-C", str(REPO_ROOT), "cat-file", "-e", f"{TAG}^{{commit}}"],
                          capture_output=True).returncode == 0


needs_tag = pytest.mark.skipif(not _tag_present(), reason=f"tag {TAG} is not in this clone (CI fetches all tags)")


@pytest.fixture(scope="module")
def tag_sources() -> bytes:
    """The real tag's looper/**/*.py as a wheel-shaped zip."""
    archive = subprocess.run(["git", "-C", str(REPO_ROOT), "archive", "--format=tar", TAG, "--", "looper"],
                             capture_output=True, check=True).stdout
    out = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle, zipfile.ZipFile(out, "w") as wheel:
        for member in bundle.getmembers():
            if member.isfile() and member.name.endswith(".py"):
                wheel.writestr(member.name, bundle.extractfile(member).read())
    return out.getvalue()


def _ops_file(tmp_path: Path, body: str) -> Path:
    directory = tmp_path / "ops"
    directory.mkdir(exist_ok=True)
    directory.chmod(0o700)
    path = directory / "ops.toml"
    path.write_text(body)
    path.chmod(0o600)
    return path


def _wheel(tmp_path: Path, files: dict[str, str] | bytes, name: str = "target.whl") -> Path:
    path = tmp_path / name
    if isinstance(files, bytes):
        path.write_bytes(files)
    else:
        with zipfile.ZipFile(path, "w") as wheel:
            for member, text in files.items():
                wheel.writestr(member, text)
    return path


def _host(tmp_path: Path, **kwargs) -> service.Host:
    return service.Host(system="Linux", home=tmp_path / "home", uid=501, environ={}, executable=__import__("sys").executable,
                        cwd=REPO_ROOT, package_root=REPO_ROOT, run=service._run, **kwargs)


def _check(tmp_path, wheel, ops, **kwargs):
    service._check_target_ops_file(_host(tmp_path), str(wheel), wheel=True, ops_path=ops, version="9.9.9", **kwargs)


WITH_MANAGER = '[server]\nport = 18834\n\n[manager]\nwork_dir = "/tmp/x"\n'
WITHOUT_MANAGER = "[server]\nport = 18834\n"


@needs_tag
def test_a_section_the_target_does_not_know_is_refused_with_its_own_message(tmp_path, tag_sources):
    wheel = _wheel(tmp_path, tag_sources)
    with pytest.raises(service.TargetOpsFileError) as refused:
        _check(tmp_path, wheel, _ops_file(tmp_path, WITH_MANAGER))
    message = str(refused.value)
    assert "9.9.9" in message and "unknown section [manager]" in message
    assert "remove [manager] from" in message and "run the command again" in message
    assert "Nothing was stopped or installed" in message


@needs_tag
def test_the_same_ops_file_without_the_section_passes(tmp_path, tag_sources):
    _check(tmp_path, _wheel(tmp_path, tag_sources), _ops_file(tmp_path, WITHOUT_MANAGER))


@needs_tag
def test_an_unknown_key_in_a_known_section_is_refused_naming_the_key(tmp_path, tag_sources):
    with pytest.raises(service.TargetOpsFileError, match=r"unknown key server\.bogus") as refused:
        _check(tmp_path, _wheel(tmp_path, tag_sources), _ops_file(tmp_path, "[server]\nport = 1\nbogus = 2\n"))
    assert "remove server.bogus from" in str(refused.value)


@needs_tag
def test_a_checkout_target_is_read_from_the_tag_and_refused_the_same_way(tmp_path):
    with pytest.raises(service.TargetOpsFileError, match=r"unknown section \[manager\]"):
        service._check_target_ops_file(_host(tmp_path), TAG, wheel=False, ops_path=_ops_file(tmp_path, WITH_MANAGER),
                                       version=TAG)
    service._check_target_ops_file(_host(tmp_path), TAG, wheel=False, ops_path=_ops_file(tmp_path, WITHOUT_MANAGER),
                                   version=TAG)


def test_the_check_runs_the_targets_code_in_an_isolated_child_not_this_process(tmp_path):
    marker = tmp_path / "ran"
    wheel = _wheel(tmp_path, {
        "looper/__init__.py": "",
        "looper/ops_config.py": f"from pathlib import Path\nPath({str(marker)!r}).write_text('x')\n"
                                "class OpsConfigError(ValueError): pass\n"
                                "def read_file(path, *, required=False): return {}\n"})
    _check(tmp_path, wheel, _ops_file(tmp_path, WITHOUT_MANAGER))
    assert marker.read_text() == "x"  # the target's own module ran, in the child


@pytest.mark.parametrize("files, why", [
    ({"looper/__init__.py": "", "looper/ops_config.py": "class OpsConfigError(ValueError): pass\n"}, "no read_file"),
    ({"looper/__init__.py": "", "looper/ops_config.py": "def broken(:\n"}, "SyntaxError"),
    ({"looper/__init__.py": ""}, "no looper/ops_config.py"),
])
def test_a_target_that_cannot_check_is_refused_unless_skipped(tmp_path, files, why):
    wheel, ops = _wheel(tmp_path, files), _ops_file(tmp_path, WITH_MANAGER)
    with pytest.raises(service.TargetOpsFileError, match="--skip-ops-check") as refused:
        _check(tmp_path, wheel, ops)
    assert "cannot check the ops file" in str(refused.value)
    _check(tmp_path, wheel, ops, skip=True)


def test_without_an_ops_file_there_is_nothing_to_check(tmp_path):
    service._check_target_ops_file(_host(tmp_path), str(tmp_path / "missing.whl"), wheel=True, ops_path=None,
                                   version="9.9.9")


def test_an_unsafe_wheel_member_is_refused(tmp_path):
    wheel = _wheel(tmp_path, {"looper/../evil.py": "x = 1\n", "looper/ops_config.py": ""})
    with pytest.raises(service.TargetOpsFileError, match="unsafe path"):
        _check(tmp_path, wheel, _ops_file(tmp_path, WITHOUT_MANAGER))


# --- through service.upgrade: refused before the service is touched --------------------------------


def _manifest() -> Manifest:
    return Manifest(
        version="9.9.9", loaded_at="2026-10-30T00:00:00+00:00",
        components={name: "a" * 64 for name in ("web", "control_plane", "keeper", "runners")},
        adoption={"run_manifest_version": 0, "work_contract": "c" * 64, "review_contract": "d" * 64,
                  "seat_tools": {"worker": "e" * 64, "reviewer": "f" * 64}, "keeper_protocols": []})


@pytest.fixture
def untouchable(tmp_path, monkeypatch):
    """A service whose every state-changing call fails the test; ops file contains a section v2.15.53 lacks."""
    import sys

    root = tmp_path / "runtime"
    token = operator_auth.ensure_token(root)
    ops_path = _ops_file(tmp_path, WITH_MANAGER)
    touched: list[str] = []
    unit = tmp_path / "looper.service"
    unit.write_text('Environment="UNIT_MARKER=service"\n')

    def forbidden(name):
        def call(*args, **kwargs):
            touched.append(name)
            pytest.fail(f"{name} ran although the target cannot read the ops file")
        return call

    def run(argv, *, env=None):
        if argv[:3] == [sys.executable, "-I", "-c"] and "sysconfig" in argv[-1]:
            return subprocess.CompletedProcess(argv, 0, json.dumps([str(REPO_ROOT / ".venv"), str(REPO_ROOT),
                                                                    str(REPO_ROOT)]), "")
        if argv[:3] == [sys.executable, "-I", "-c"] and "sys.prefix" in argv[-1]:
            return subprocess.CompletedProcess(argv, 0, str(REPO_ROOT / ".venv"), "")
        if argv[:3] == [sys.executable, "-I", "-c"]:
            return service._run(argv)  # the target's ops-file reader, run for real
        if argv[0] == "git":
            return service._run(argv)
        touched.append(" ".join(argv))
        pytest.fail(f"unexpected command {argv}")

    reads: list[str] = []
    host = service.Host(
        system="Linux", home=tmp_path / "home", uid=501, environ={}, executable=sys.executable,
        cwd=REPO_ROOT, package_root=REPO_ROOT, run=run,
        sleep=forbidden("sleep"), port_in_use=forbidden("port_in_use"), get_whoami=forbidden("get_whoami"),
        get_status=lambda *a, **k: reads.append("status") or {"status": "ok"},
        get_components=lambda *a, **k: reads.append("components") or _manifest().to_dict(),
        system_operation=forbidden("drain"))
    state = service.State(installed=True, loaded=True, running=True, pid=1234, port=18834,
                          log_path=root / "logs/serve.log", runtime_root=root)
    manager = SimpleNamespace(
        host=host, unit_argv=lambda: service.looper_command(host.executable) + ["serve"],
        unit_path=unit, state=lambda: state,
        unit_settings=lambda **kwargs: (18834, state.log_path, root),
        ops=lambda: OpsConfig(runtime_root=root, path=ops_path), start=forbidden("start"), stop=forbidden("stop"),
        remove=forbidden("remove"))
    monkeypatch.setattr(service, "manager", lambda host, label: manager)
    monkeypatch.setattr(service, "_install_target", forbidden("install"))
    monkeypatch.setattr(service, "_execute_plan", forbidden("execute"))
    monkeypatch.setattr(service, "_prepare_checkout_dependencies", forbidden("prepare"))
    monkeypatch.setattr(components, "manifest_from_wheel", lambda path: _manifest())
    monkeypatch.setattr(components, "manifest_from_git", lambda *a: _manifest())
    return SimpleNamespace(host=host, ops_path=ops_path, touched=touched, reads=reads, token=token)


@needs_tag
@pytest.mark.parametrize("dry_run", [False, True], ids=["upgrade", "dry-run"])
def test_upgrade_to_an_older_wheel_refuses_before_anything_is_read_stopped_or_installed(
        untouchable, tmp_path, tag_sources, dry_run):
    wheel = _wheel(tmp_path, tag_sources)
    with pytest.raises(service.TargetOpsFileError, match=r"unknown section \[manager\]") as refused:
        service.upgrade(untouchable.host, to=str(wheel), dry_run=dry_run)
    assert "remove [manager] from" in str(refused.value)
    assert untouchable.touched == [] and untouchable.reads == []


@needs_tag
def test_upgrade_to_an_older_wheel_proceeds_to_the_plan_when_the_ops_file_is_readable(untouchable, tmp_path, tag_sources):
    _ops_file(tmp_path, WITHOUT_MANAGER)
    wheel = _wheel(tmp_path, tag_sources)
    out = service.upgrade(untouchable.host, to=str(wheel), dry_run=True)
    assert out.startswith("plan") and untouchable.reads == ["components", "status"]


def test_upgrade_skip_flag_bypasses_a_target_that_cannot_check(untouchable, tmp_path):
    wheel = _wheel(tmp_path, {"looper/__init__.py": "", "looper/ops_config.py": ""})
    with pytest.raises(service.TargetOpsFileError, match="--skip-ops-check"):
        service.upgrade(untouchable.host, to=str(wheel), dry_run=True)
    assert untouchable.reads == []
    assert service.upgrade(untouchable.host, to=str(wheel), dry_run=True, skip_ops_check=True).startswith("plan")


def test_cli_passes_the_skip_flag_and_defaults_it_off(monkeypatch):
    seen = []
    monkeypatch.setattr(service, "upgrade", lambda host, **kwargs: seen.append(kwargs["skip_ops_check"]) or "ok")
    monkeypatch.setattr(service.Host, "current", classmethod(lambda cls: None))
    assert cli.main(["service", "upgrade", "--dry-run"]) == 0
    assert cli.main(["service", "upgrade", "--dry-run", "--skip-ops-check"]) == 0
    assert seen == [False, True]
