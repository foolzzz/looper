"""The service commands refuse an exposed server without a password before they stop the running one, and a new
installation shows its sign-in once (on a terminal) and sets up loopercli."""

from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from looper import ops_config
from looper.agents import operator_auth, service
from looper.agents.service import ServiceError

REPO_ROOT = Path(__file__).resolve().parents[1]
STALE = "The installed service was not stopped or changed."


def _host(tmp_path: Path, **environ: str) -> service.Host:
    return service.Host(system="Linux", home=tmp_path / "home", uid=501, environ=environ, executable=sys.executable,
                        cwd=REPO_ROOT, package_root=REPO_ROOT, run=service._run)


def _ops(tmp_path: Path, host: str, *, public_url: str = "") -> ops_config.OpsConfig:
    root = tmp_path / "root"
    root.mkdir(mode=0o700, exist_ok=True)
    path = root / "ops.toml"
    path.write_text("")
    return ops_config.OpsConfig(runtime_root=root, path=path, host=host, public_url=public_url)


class Stub:
    """A service manager that records what the command does to the running service."""

    kind = "stub"

    def __init__(self, tmp_path: Path, ops: ops_config.OpsConfig | None) -> None:
        self.calls: list[str] = []
        self.unit_path = tmp_path / "unit"
        self.unit_path.write_text("unit")
        self._ops = ops

    def ops(self):
        return self._ops

    def unit_settings(self, *, explicit_port: bool = False):
        return 8999, None, self._ops.runtime_root if self._ops else None

    def state(self):
        self.calls.append("state")
        return SimpleNamespace(pid=1, running=True)

    def stop(self) -> None:
        self.calls.append("stop")

    def start(self) -> None:
        self.calls.append("start")


def _patch(monkeypatch: pytest.MonkeyPatch, stub: Stub) -> None:
    monkeypatch.setattr(service, "manager", lambda host, label: stub)


EXPOSED = ["0.0.0.0", "::", "192.0.2.7"]


@pytest.mark.parametrize("host_name", EXPOSED)
@pytest.mark.parametrize("command", ["install", "restart", "planned_restart", "upgrade"])
def test_an_exposed_bind_without_a_password_is_refused_before_anything_is_stopped(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, host_name: str) -> None:
    ops = _ops(tmp_path, host_name)
    operator_auth.ensure_token(ops.runtime_root)  # an existing installation
    stub = Stub(tmp_path, ops)
    _patch(monkeypatch, stub)
    host = _host(tmp_path)
    with pytest.raises(ServiceError) as refused:
        if command == "install":
            service.install(host, ops)
        elif command == "restart":
            service.restart(host)
        elif command == "planned_restart":
            service.restart(host, drain=True)
        else:
            service.upgrade(host, to="origin/main")
    assert f'host = "{host_name}"' in str(refused.value) and STALE in str(refused.value)
    assert "set-password --generate" in str(refused.value)
    assert "stop" not in stub.calls and "start" not in stub.calls
    if command == "install":
        assert stub.unit_path.read_text() == "unit"  # the unit file was not rewritten either


@pytest.mark.parametrize("command", ["restart", "planned_restart", "upgrade"])
def test_a_password_lets_the_same_command_past_the_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                         command: str) -> None:
    ops = _ops(tmp_path, "0.0.0.0")
    operator_auth.ensure_token(ops.runtime_root)
    operator_auth.set_password(ops.runtime_root, "admin", "a long private password")
    stub = Stub(tmp_path, ops)
    _patch(monkeypatch, stub)
    try:
        {"restart": lambda: service.restart(_host(tmp_path)),
         "planned_restart": lambda: service.restart(_host(tmp_path), drain=True),
         "upgrade": lambda: service.upgrade(_host(tmp_path), to="origin/main")}[command]()
    except ServiceError as exc:  # it fails later, on the stub; never on the exposure check
        assert STALE not in str(exc)
    except Exception:  # noqa: BLE001
        pass


def test_a_loopback_service_without_a_password_is_not_refused(tmp_path: Path) -> None:
    ops = _ops(tmp_path, "127.0.0.1")
    operator_auth.ensure_token(ops.runtime_root)
    service._refuse_exposed(ops)
    service._refuse_exposed(None)


def test_a_first_install_that_listens_beyond_this_machine_is_not_refused(tmp_path: Path) -> None:
    """Its first start generates the sign-in."""
    service._refuse_exposed(_ops(tmp_path, "0.0.0.0"))


# --- the target version's own check, before the old service stops ---


def _wheel(tmp_path: Path, *, with_exposure: bool) -> Path:
    path = tmp_path / "target.whl"
    with zipfile.ZipFile(path, "w") as wheel:
        wheel.writestr("looper/__init__.py", "")
        wheel.writestr("looper/agents/__init__.py", "")
        wheel.writestr("looper/ops_config.py", "class OpsConfigError(ValueError): pass\n"
                       "def read_file(path, *, required=False): return {'host': '0.0.0.0'}\n")
        if with_exposure:
            for name in ("exposure", "operator_auth", "request_guard", "held_file"):
                wheel.writestr(f"looper/agents/{name}.py", (REPO_ROOT / "looper/agents" / f"{name}.py").read_text())
    return path


def _check(tmp_path: Path, wheel: Path, root: Path, **kwargs) -> None:
    ops = tmp_path / "ops.toml"
    ops.write_text("")
    service._check_target_ops_file(_host(tmp_path), str(wheel), wheel=True, ops_path=ops, version="9.9.9",
                                   runtime_root=root, **kwargs)


def test_a_target_that_would_refuse_this_server_is_refused_before_the_upgrade(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    operator_auth.ensure_token(root)
    with pytest.raises(service.TargetOpsFileError) as refused:
        _check(tmp_path, _wheel(tmp_path, with_exposure=True), root)
    assert "the target 9.9.9 would refuse to start this server" in str(refused.value)
    assert "accepts connections from other machines" in str(refused.value)
    assert "was not stopped or changed" in str(refused.value)


def test_the_target_check_passes_with_a_password_or_for_a_root_that_never_started(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    wheel = _wheel(tmp_path, with_exposure=True)
    _check(tmp_path, wheel, root)  # no token yet
    operator_auth.ensure_token(root)
    operator_auth.set_password(root, "admin", "a long private password")
    _check(tmp_path, wheel, root)


def test_a_target_without_the_exposure_check_is_not_asked_for_it(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    operator_auth.ensure_token(root)
    _check(tmp_path, _wheel(tmp_path, with_exposure=False), root)


# --- what a new installation shows ---


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture
def client_file(tmp_path: Path) -> Path:
    return tmp_path / "config" / "client.json"


def test_the_first_install_shows_the_sign_in_on_a_terminal_only(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client_file: Path) -> None:
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    operator_auth.bootstrap(root)
    credentials = operator_auth.read_credentials(root)
    host = _host(tmp_path, LOOPER_CLIENT_FILE=str(client_file))

    monkeypatch.setattr(sys, "stdout", io.StringIO())
    plain = "\n".join(service._sign_in_lines(host, root, True))
    assert credentials.password not in plain and credentials.user not in plain
    assert "looper auth show-password" in plain

    monkeypatch.setattr(sys, "stdout", _Terminal())
    shown = "\n".join(service._sign_in_lines(host, root, True))
    assert credentials.user in shown and credentials.password in shown
    assert str(root / operator_auth.CREDENTIALS_FILE) in shown and "deletes it" in shown

    again = "\n".join(service._sign_in_lines(host, root, False))  # not a first start: nothing is shown
    assert credentials.password not in again and credentials.user not in again


def test_install_sets_up_loopercli_without_a_server_it_says_how_to_finish(
        tmp_path: Path, client_file: Path) -> None:
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    lines = service._sign_in_lines(_host(tmp_path, LOOPER_CLIENT_FILE=str(client_file)), root, False)
    assert any("loopercli login --local" in line and "not set up" in line for line in lines)
    assert not client_file.exists()
