"""``loopercli skill install|status|uninstall``: links or copies the packaged skill into the host agents' skill
directories (RFC ``looper-client-skill`` §13). Every test runs against a temporary HOME; no database, no network."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from looper import loopercli

PACKAGED = loopercli._skill_directory()
MARKER = loopercli.SKILL_MARKER


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "home"
    root.mkdir()
    for name in ("CODEX_HOME", "DSH_HOME", "DSH_AGENTS_HOME", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(root))
    return root


def run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = loopercli.main(["skill", *args])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def target(home: Path, agent: str) -> Path:
    return {"claude": home / ".claude" / "skills", "codex": home / ".codex" / "skills",
            "dsh": home / ".dsh" / "skills", "agents": home / ".agents" / "skills"}[agent] / "looper-skill"


def tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def test_install_links_each_agent_to_the_packaged_directory(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for agent in ("claude", "codex", "dsh", "agents"):
        (home / f".{agent}").mkdir()
        code, out, _ = run(capsys, "install", "--agent", agent)
        assert code == 0 and "linked" in out
        link = target(home, agent)
        assert link.is_symlink() and link.resolve() == PACKAGED.resolve()
        assert (link.parent.stat().st_mode & 0o777) == 0o700
    assert tree(home) == sorted(
        [f".{a}" for a in ("claude", "codex", "dsh", "agents")]
        + [f".{a}/skills" for a in ("claude", "codex", "dsh", "agents")]
        + [f".{a}/skills/looper-skill" for a in ("claude", "codex", "dsh", "agents")])


def test_install_twice_is_already_installed(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".codex").mkdir()
    assert run(capsys, "install", "--agent", "codex")[0] == 0
    code, out, _ = run(capsys, "install", "--agent", "codex")
    assert code == 0 and "already installed" in out


def test_environment_overrides_move_the_targets(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                capsys: pytest.CaptureFixture[str]) -> None:
    homes = {name: tmp_path / name.lower() for name in ("CODEX_HOME", "DSH_HOME", "DSH_AGENTS_HOME",
                                                       "CLAUDE_CONFIG_DIR")}
    for name, path in homes.items():
        path.mkdir()
        monkeypatch.setenv(name, str(path))
    assert run(capsys, "install", "--agent", "claude")[0] == 0
    assert run(capsys, "install", "--agent", "codex")[0] == 0
    assert run(capsys, "install", "--agent", "dsh")[0] == 0
    assert run(capsys, "install", "--agent", "agents")[0] == 0
    for path in homes.values():
        assert (path / "skills" / "looper-skill").is_symlink()
    assert not list(home.iterdir())


def test_missing_agent_home_is_not_created(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = run(capsys, "install", "--agent", "dsh")
    assert code == 1 and "agent not found" in err + out
    assert tree(home) == []
    code, out, _ = run(capsys, "install", "--agent", "all")
    assert code == 0 and "agent not found" in out
    assert tree(home) == []


def test_all_installs_the_three_hosts_and_skips_the_shared_directory(home: Path,
                                                                      capsys: pytest.CaptureFixture[str]) -> None:
    for name in (".claude", ".codex", ".agents"):
        (home / name).mkdir()
    code, out, _ = run(capsys, "install")
    assert code == 0
    assert target(home, "claude").is_symlink() and target(home, "codex").is_symlink()
    assert not (home / ".dsh").exists() and not target(home, "agents").exists()
    assert "agent not found" in out


def test_foreign_content_is_refused_and_untouched(home: Path, tmp_path: Path,
                                                  capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".claude").mkdir()
    (home / ".codex").mkdir()
    (home / ".dsh").mkdir()
    skills = home / ".claude" / "skills"
    skills.mkdir()
    (skills / "looper-skill").mkdir()
    (skills / "looper-skill" / "SKILL.md").write_text("---\nname: other\ndescription: mine\n---\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (home / ".codex" / "skills").mkdir()
    (home / ".codex" / "skills" / "looper-skill").symlink_to(elsewhere)
    (home / ".dsh" / "skills").mkdir()
    (home / ".dsh" / "skills" / "looper-skill").write_text("a file")
    for agent in ("claude", "codex", "dsh"):
        code, out, err = run(capsys, "install", "--agent", agent)
        assert code == 1 and "other content present" in out + err
        code, _, _ = run(capsys, "install", "--agent", agent, "--force")
        assert code == 1 or agent == "codex"
    assert (skills / "looper-skill" / "SKILL.md").read_text().startswith("---\nname: other")
    assert (home / ".dsh" / "skills" / "looper-skill").read_text() == "a file"
    # --force replaces a link that points elsewhere, and nothing it pointed at
    link = home / ".codex" / "skills" / "looper-skill"
    assert link.resolve() == PACKAGED.resolve() and elsewhere.is_dir()
    # uninstall leaves the foreign content alone too
    run(capsys, "uninstall", "--agent", "claude")
    run(capsys, "uninstall", "--agent", "dsh")
    assert (skills / "looper-skill" / "SKILL.md").is_file()
    assert (home / ".dsh" / "skills" / "looper-skill").is_file()


def test_copy_marks_detects_stale_and_uninstalls(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".codex").mkdir()
    code, out, _ = run(capsys, "install", "--agent", "codex", "--copy")
    destination = target(home, "codex")
    assert code == 0 and not destination.is_symlink() and (destination / MARKER).is_file()
    assert (destination / "SKILL.md").read_bytes() == (PACKAGED / "SKILL.md").read_bytes()
    code, out, _ = run(capsys, "status", "--agent", "codex", "--json")
    entry = json.loads(out)["targets"][0]
    assert entry["state"] == "copied" and entry["stale"] is False
    (destination / "SKILL.md").write_text("old")
    entry = json.loads(run(capsys, "status", "--agent", "codex", "--json")[1])["targets"][0]
    assert entry["stale"] is True
    assert "stale" in run(capsys, "status", "--agent", "codex")[1]
    # a stale copy is refreshed without --force; a re-run of an up-to-date copy is a no-op
    assert run(capsys, "install", "--agent", "codex", "--copy")[0] == 0
    assert (destination / "SKILL.md").read_bytes() == (PACKAGED / "SKILL.md").read_bytes()
    assert "already installed" in run(capsys, "install", "--agent", "codex", "--copy")[1]
    assert run(capsys, "uninstall", "--agent", "codex")[0] == 0
    assert not destination.exists() and destination.parent.is_dir()


def test_a_copy_with_extra_files_is_never_removed(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".codex").mkdir()
    run(capsys, "install", "--agent", "codex", "--copy")
    destination = target(home, "codex")
    (destination / "notes.txt").write_text("mine")
    assert run(capsys, "uninstall", "--agent", "codex")[0] == 1
    assert run(capsys, "install", "--agent", "codex", "--force")[0] == 1
    assert (destination / "notes.txt").read_text() == "mine"


def test_force_replaces_an_unmarked_previous_copy_of_this_skill(home: Path,
                                                                capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".claude").mkdir()
    old = target(home, "claude")
    old.mkdir(parents=True)
    (old / "SKILL.md").write_text("---\nname: looper-skill\ndescription: old\n---\nold text\n")
    entry = json.loads(run(capsys, "status", "--agent", "claude", "--json")[1])["targets"][0]
    assert entry["state"] == "other" and entry["previous_copy"] is True
    assert run(capsys, "install", "--agent", "claude")[0] == 1
    assert run(capsys, "uninstall", "--agent", "claude")[0] == 1 and old.is_dir()
    assert run(capsys, "install", "--agent", "claude", "--force")[0] == 0
    assert old.is_symlink() and old.resolve() == PACKAGED.resolve()


def test_status_reports_every_state_and_its_json_shape(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".claude").mkdir()
    (home / ".codex").mkdir()
    run(capsys, "install", "--agent", "codex")
    code, out, _ = run(capsys, "status", "--json")
    assert code == 0
    targets = {entry["agent"]: entry for entry in json.loads(out)["targets"]}
    assert list(targets) == ["claude", "codex", "dsh", "agents"]
    assert targets["claude"]["state"] == "not_installed"
    assert targets["codex"]["state"] == "linked" and targets["codex"]["stale"] is False
    assert targets["dsh"]["state"] == "agent_missing"
    assert targets["codex"]["path"] == str(target(home, "codex"))
    text = run(capsys, "status")[1]
    assert "not installed" in text and "linked" in text and "agent home missing" in text


def test_uninstall_removes_only_our_link_and_is_idempotent(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".claude").mkdir()
    (home / ".dsh").mkdir()
    run(capsys, "install", "--agent", "claude")
    code, out, _ = run(capsys, "uninstall")
    assert code == 0 and not target(home, "claude").exists() and "removed" in out
    assert PACKAGED.is_dir()
    assert run(capsys, "uninstall", "--agent", "claude")[0] == 0
    code, out, _ = run(capsys, "uninstall", "--agent", "codex")
    assert code == 0 and "not installed" in out


def test_install_json_shape_and_nothing_outside_home(home: Path, tmp_path: Path,
                                                     capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".claude").mkdir()
    before = tree(tmp_path)
    code, out, _ = run(capsys, "install", "--agent", "claude", "--json")
    entry = json.loads(out)["targets"][0]
    assert code == 0 and entry["agent"] == "claude" and entry["action"] == "linked"
    assert entry["path"] == str(target(home, "claude"))
    assert [p for p in tree(tmp_path) if p not in before and not p.startswith("home/")] == []
    assert not (tmp_path / ".config").exists()


def test_a_relative_environment_override_is_refused(home: Path, monkeypatch: pytest.MonkeyPatch,
                                                    capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("CODEX_HOME", "relative/codex")
    code, _, err = run(capsys, "install", "--agent", "codex")
    assert code == 1 and "CODEX_HOME" in err and not os.path.exists("relative")
