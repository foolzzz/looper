"""``[manager] work_dir``: each Manager's main session works in its own directory under a base, validated at start.

Unset, nothing changes: every Manager keeps ``ManagerConfig.work_dir`` and the prompt has no source-location note."""

from __future__ import annotations

import stat
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from looper.agents.session_routing import SessionKey, SessionKind
from looper import ops_config as ops
from looper.agents import manager_work_dir
from looper.agents.agent_settings import resolve
from looper.agents.manager_work_dir import ManagerWorkDirError
from looper.agents.tiers.manager import ManagerAgent, ManagerConfig
from tests.test_ops_config import Flags
from tests.test_scenario_manager_agent import _definition


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return tmp_path / "home"


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# --- the ops key -------------------------------------------------------------------------------------------------


def test_the_key_is_file_only_absolute_and_rendered_only_when_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    setting = next(s for s in ops.SETTINGS if s.name == "manager_work_dir")
    assert (setting.section, setting.key, setting.variables) == ("manager", "work_dir", ())
    monkeypatch.setattr(ops, "DOTENV", tmp_path / ".env", raising=False)
    runtime = tmp_path / "runtime"
    (runtime / "ops").mkdir(parents=True, mode=0o700)
    file = runtime / "ops" / "server.toml"

    def load() -> ops.OpsConfig:
        return ops.load(Flags(runtime_root=runtime), require_database=False)

    file.write_text("")
    file.chmod(0o600)
    assert load().manager_work_dir == ""
    assert "manager" not in tomllib.loads(ops.render(load()))

    base = str(tmp_path / "managers")
    file.write_text(f'[manager]\nwork_dir = "{base}"\n')
    assert load().manager_work_dir == base
    assert tomllib.loads(ops.render(load()))["manager"] == {"work_dir": base}

    for bad in ('"relative/dir"', '""', "5"):
        file.write_text(f"[manager]\nwork_dir = {bad}\n")
        with pytest.raises(ops.OpsConfigError, match=r"manager\.work_dir"):
            load()


# --- the start-up validation: every refusal, and nothing created for a refused path -------------------------------


@pytest.fixture
def runtime(tmp_path: Path) -> Path:
    path = tmp_path / "runtime"
    path.mkdir()
    return path


def test_a_usable_base_is_created_private(tmp_path: Path, runtime: Path) -> None:
    base = tmp_path / "a" / "managers"
    assert manager_work_dir.validate(base, runtime) == base.resolve()
    assert _mode(base) == 0o700
    assert manager_work_dir.validate(base, runtime) == base.resolve()  # an existing one is fine


def test_a_relative_base_is_refused(runtime: Path) -> None:
    with pytest.raises(ManagerWorkDirError, match="absolute"):
        manager_work_dir.validate(Path("relative"), runtime)


def test_a_base_inside_the_service_checkout_is_refused(runtime: Path) -> None:
    base = manager_work_dir.source_dir() / "scratch-managers"
    with pytest.raises(ManagerWorkDirError, match="not usable"):
        manager_work_dir.validate(base, runtime)
    assert not base.exists()


def test_a_base_holding_the_service_checkout_is_refused(runtime: Path) -> None:
    with pytest.raises(ManagerWorkDirError, match="not usable"):
        manager_work_dir.validate(manager_work_dir.source_dir().parent, runtime)


@pytest.mark.parametrize("where", ["runtime", "runtime/child"])
def test_a_base_inside_the_runtime_root_is_refused(runtime: Path, where: str) -> None:
    base = runtime.parent / where
    with pytest.raises(ManagerWorkDirError, match="runtime root"):
        manager_work_dir.validate(base, runtime)
    assert not (runtime / "child").exists()


@pytest.mark.parametrize("area", [".looper", ".config/looper"])
@pytest.mark.parametrize("child", ["", "work"])
def test_a_base_inside_the_client_directories_is_refused(home: Path, runtime: Path, area: str, child: str) -> None:
    base = home / area / child if child else home / area
    with pytest.raises(ManagerWorkDirError, match="settings directory"):
        manager_work_dir.validate(base, runtime)
    assert not (home / area / "work").exists()


@pytest.mark.parametrize("name", [".git", ".venv"])
def test_a_base_with_a_repository_or_environment_is_refused(tmp_path: Path, runtime: Path, name: str) -> None:
    base = tmp_path / "managers"
    (base / name).mkdir(parents=True)
    with pytest.raises(ManagerWorkDirError, match=name):
        manager_work_dir.validate(base, runtime)


def test_a_base_that_is_a_file_is_refused(tmp_path: Path, runtime: Path) -> None:
    base = tmp_path / "file"
    base.write_text("x")
    with pytest.raises(ManagerWorkDirError, match="not a directory"):
        manager_work_dir.validate(base, runtime)


def test_a_link_into_the_checkout_is_refused(tmp_path: Path, runtime: Path) -> None:
    link = tmp_path / "link"
    link.symlink_to(manager_work_dir.source_dir())
    with pytest.raises(ManagerWorkDirError, match="not usable"):
        manager_work_dir.validate(link, runtime)


def test_each_manager_gets_its_own_private_directory(tmp_path: Path) -> None:
    first = manager_work_dir.manager_dir(tmp_path, "manager", tmp_path / "rt")
    second = manager_work_dir.manager_dir(tmp_path, "manager-review", tmp_path / "rt")
    assert first != second and first.parent == second.parent == tmp_path
    assert (_mode(first), _mode(second)) == (0o700, 0o700)
    assert manager_work_dir.manager_dir(tmp_path, "manager", tmp_path / "rt") == first


@pytest.mark.parametrize("bad", ["", "..", "a/b", ".hidden", "manager review"])
def test_an_id_that_is_not_a_name_is_refused(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ManagerWorkDirError, match="cannot name"):
        manager_work_dir.manager_dir(tmp_path, bad, tmp_path / "rt")


def _child_refused(base: Path, runtime: Path, match: str) -> None:
    with pytest.raises(ManagerWorkDirError, match=match):
        manager_work_dir.manager_dir(base, "manager-x", runtime)


def test_a_child_that_is_a_link_is_refused(tmp_path: Path, runtime: Path) -> None:
    base = tmp_path / "managers"
    base.mkdir()
    (base / "manager-x").symlink_to(manager_work_dir.source_dir())
    _child_refused(base, runtime, "link")


def test_a_child_that_is_a_link_to_another_directory_inside_the_base_is_refused(tmp_path: Path, runtime: Path) -> None:
    base = tmp_path / "managers"
    (base / "other").mkdir(parents=True)
    (base / "manager-x").symlink_to(base / "other")
    _child_refused(base, runtime, "link")


def test_a_child_that_is_a_file_is_refused(tmp_path: Path, runtime: Path) -> None:
    base = tmp_path / "managers"
    base.mkdir()
    (base / "manager-x").write_text("x")
    _child_refused(base, runtime, "work directory of Manager manager-x")


@pytest.mark.parametrize("name", [".git", ".venv"])
def test_a_child_with_a_repository_or_environment_is_refused(tmp_path: Path, runtime: Path, name: str) -> None:
    base = tmp_path / "managers"
    (base / "manager-x" / name).mkdir(parents=True)
    _child_refused(base, runtime, name)


def test_a_child_that_holds_the_runtime_root_is_refused(tmp_path: Path) -> None:
    base = tmp_path / "managers"
    runtime = base / "manager-x" / "rt"
    runtime.mkdir(parents=True)
    _child_refused(base, runtime, "runtime root")


def test_a_child_inside_the_client_directories_is_refused(tmp_path: Path, runtime: Path,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    base = tmp_path / "managers"
    (base / "manager-x").mkdir(parents=True)
    monkeypatch.setattr(manager_work_dir, "_home_areas", lambda: (str(base / "manager-x"),))
    _child_refused(base, runtime, "settings directory")


# --- the Manager -------------------------------------------------------------------------------------------------


def _agent(tmp_path: Path, manager_id: str = "manager-review", **config: Any) -> ManagerAgent:
    return ManagerAgent(config=ManagerConfig(work_dir=tmp_path / "cwd", **config), runtime_root=tmp_path / "rt",
                        definition=_definition(id=manager_id))


def test_unset_every_manager_keeps_the_shared_directory_and_the_prompt(tmp_path: Path) -> None:
    for manager_id in ("manager-review", "manager-other"):
        agent = _agent(tmp_path, manager_id)
        assert agent._session_work_dir() == tmp_path / "cwd"
        assert agent._main_work_dir() == tmp_path / "cwd"
        prompt = agent._composed_prompt(resolve("manager", {}))
        assert prompt.layers["contract"]["name"] == "TOOLS_CONTRACT+SCOPE_CONTRACT"
        assert "Looper source" not in prompt.text
    assert not (tmp_path / "cwd").exists()  # nothing was created


def test_set_each_manager_works_in_its_own_directory(tmp_path: Path) -> None:
    base = tmp_path / "base"
    base.mkdir()
    one = _agent(tmp_path, "manager-review", work_dir_base=base)
    two = _agent(tmp_path, "manager-other", work_dir_base=base)
    assert one._session_work_dir() == base / "manager-review"
    assert two._session_work_dir() == base / "manager-other"
    assert (_mode(base / "manager-review"), _mode(base / "manager-other")) == (0o700, 0o700)
    assert not (tmp_path / "cwd").exists()


def test_set_a_routed_chat_session_keeps_its_own_directory(tmp_path: Path) -> None:
    import dataclasses

    base = tmp_path / "base"
    base.mkdir()
    agent = _agent(tmp_path, work_dir_base=base)
    route = SessionKey(SessionKind.GROUP, "lark", "abc")
    session = dataclasses.replace(agent._sessions["main"], key=route.text, route=route)
    token = agent._current.set(session)
    try:
        path = agent._session_work_dir()
    finally:
        agent._current.reset(token)
    assert base not in path.parents and (tmp_path / "rt") in path.parents


def test_set_the_prompt_names_the_source_once_and_unset_it_does_not(tmp_path: Path) -> None:
    source = tmp_path / "source"
    agent = _agent(tmp_path, work_dir_base=tmp_path / "base", source_dir=source)
    prompt = agent._composed_prompt(resolve("manager", {}))
    assert prompt.layers["contract"]["name"].endswith("+SOURCE_LOCATION")
    assert prompt.text.count(manager_work_dir.source_note(source)) == 1


def test_set_the_resident_command_uses_the_manager_directory_and_still_resumes(tmp_path: Path) -> None:
    """A session started in the old directory is resumed by id only: the command carries ``--resume`` whatever the
    directory (the CLI finds the session by its id; measured across directories on the installed CLI)."""
    base = tmp_path / "base"
    base.mkdir()
    agent = _agent(tmp_path, work_dir_base=base)
    seen: dict[str, Any] = {}

    class Runtime:
        def resident_command(self, executable: str, *, cwd: Any, prompt_file: Any, launch: Any) -> list[str]:
            seen["cwd"] = cwd
            return [executable]

        def resume_args(self, session_id: str) -> list[str]:
            return ["--resume", session_id]

    launch = SimpleNamespace(runtime=Runtime(), executable=lambda binary: binary)
    agent._sessions["main"].session_id = "sess-old"
    command = agent._claude_command(tmp_path / "prompt.md", launch)  # type: ignore[arg-type]
    assert seen["cwd"] == base / "manager-review"
    assert command[-2:] == ["--resume", "sess-old"]
