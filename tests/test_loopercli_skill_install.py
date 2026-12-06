"""``loopercli skill install|status|uninstall``: links or copies the packaged skill into the host agents' skill
directories (RFC ``looper-client-skill`` §13). Every test runs against a temporary HOME; no database, no network."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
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
        assert code == 1 and "other content present" in out + err and "error:" in err
    # even with --force, a real directory and a file are not ours to replace
    assert run(capsys, "install", "--agent", "claude", "--force")[0] == 1
    assert run(capsys, "install", "--agent", "dsh", "--force")[0] == 1
    # --force replaces a link that points elsewhere, and nothing it pointed at
    assert run(capsys, "install", "--agent", "codex", "--force")[0] == 0
    assert (skills / "looper-skill" / "SKILL.md").read_text().startswith("---\nname: other")
    assert (home / ".dsh" / "skills" / "looper-skill").read_text() == "a file"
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
    entry = json.loads(out)["result"]["targets"][0]
    assert entry["state"] == "copied" and entry["stale"] is False
    # an older release's copy: its files and its manifest agree, but differ from the packaged skill
    (destination / "SKILL.md").write_text("old")
    marker = json.loads((destination / MARKER).read_text())
    marker["files"]["SKILL.md"] = hashlib.sha256(b"old").hexdigest()
    (destination / MARKER).write_text(json.dumps(marker))
    entry = json.loads(run(capsys, "status", "--agent", "codex", "--json")[1])["result"]["targets"][0]
    assert entry["stale"] is True
    assert "stale" in run(capsys, "status", "--agent", "codex")[1]
    # a stale copy is refreshed without --force; a re-run of an up-to-date copy is a no-op
    assert run(capsys, "install", "--agent", "codex", "--copy")[0] == 0
    assert (destination / "SKILL.md").read_bytes() == (PACKAGED / "SKILL.md").read_bytes()
    assert "already installed" in run(capsys, "install", "--agent", "codex", "--copy")[1]
    assert run(capsys, "uninstall", "--agent", "codex")[0] == 0
    assert not destination.exists() and destination.parent.is_dir()


def test_a_hand_made_marker_does_not_make_a_directory_ours(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".claude").mkdir()
    mine = target(home, "claude")
    mine.mkdir(parents=True)
    (mine / "SKILL.md").write_text("---\nname: looper-skill\ndescription: mine\n---\nmy words\n")
    (mine / loopercli.SKILL_MARKER).write_text("")
    entry = json.loads(run(capsys, "status", "--agent", "claude", "--json")[1])["result"]["targets"][0]
    assert entry["state"] == "other" and entry["owned"] is False
    for args in (("install",), ("install", "--force"), ("install", "--copy", "--force"), ("uninstall",),
                 ("uninstall", "--force")):
        code, _, err = run(capsys, *args, "--agent", "claude")
        assert code == 1 and "error:" in err, args
    assert (mine / "SKILL.md").read_text().endswith("my words\n")


def test_an_unmarked_directory_named_like_this_skill_is_never_replaced(home: Path,
                                                                      capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".claude").mkdir()
    old = target(home, "claude")
    old.mkdir(parents=True)
    (old / "SKILL.md").write_text("---\nname: looper-skill\ndescription: old\n---\nold text\n")
    assert run(capsys, "install", "--agent", "claude", "--force")[0] == 1
    assert (old / "SKILL.md").read_text().endswith("old text\n") and not old.is_symlink()


def test_a_copy_the_user_changed_is_refused_then_only_its_install_files_are_replaced(
        home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".codex").mkdir()
    run(capsys, "install", "--agent", "codex", "--copy")
    destination = target(home, "codex")
    (destination / "SKILL.md").write_text("edited by the user")
    (destination / "notes.txt").write_text("mine")
    status = json.loads(run(capsys, "status", "--agent", "codex", "--json")[1])["result"]["targets"][0]
    assert status["state"] == "other" and status["owned"] is True
    assert status["problems"] == ["SKILL.md (changed)", "notes.txt (not written by install)"]
    for args in (("install", "--copy"), ("install",), ("uninstall",)):
        code, out, err = run(capsys, *args, "--agent", "codex")
        assert code == 1 and "SKILL.md" in err and "notes.txt" in err, args
    assert (destination / "SKILL.md").read_text() == "edited by the user"
    # a link cannot replace a directory that still holds the user's file
    code, _, err = run(capsys, "install", "--agent", "codex", "--force")
    assert code == 1 and "notes.txt" in err and (destination / "notes.txt").read_text() == "mine"
    assert (destination / "SKILL.md").read_text() == "edited by the user"  # a refusal changes nothing
    # --copy --force rewrites only the files install wrote and keeps the rest
    assert run(capsys, "install", "--agent", "codex", "--copy", "--force")[0] == 0
    assert (destination / "SKILL.md").read_bytes() == (PACKAGED / "SKILL.md").read_bytes()
    assert (destination / "notes.txt").read_text() == "mine"
    (destination / "SKILL.md").write_text("edited again")
    assert run(capsys, "uninstall", "--agent", "codex", "--force")[0] == 0
    assert [p.name for p in destination.iterdir()] == ["notes.txt"]


def test_a_copy_that_gained_a_linked_directory_is_not_followed_or_half_removed(
        home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".codex").mkdir()
    run(capsys, "install", "--agent", "codex", "--copy")
    destination = target(home, "codex")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    (destination / "extra").symlink_to(outside, target_is_directory=True)
    assert run(capsys, "uninstall", "--agent", "codex")[0] == 1
    assert (destination / "SKILL.md").is_file()
    assert run(capsys, "uninstall", "--agent", "codex", "--force")[0] == 0
    assert (outside / "keep.txt").read_text() == "keep" and (destination / "extra").is_symlink()
    assert not (destination / "SKILL.md").exists()


def test_a_skills_path_that_is_a_broken_link_or_a_file_is_an_error_not_a_traceback(
        home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".claude").mkdir()
    (home / ".codex").mkdir()
    (home / ".claude" / "skills").symlink_to(home / "nowhere")
    (home / ".codex" / "skills").write_text("a file")
    for agent in ("claude", "codex"):
        code, _, err = run(capsys, "install", "--agent", agent)
        assert code == 1 and "not a directory" in err and "Traceback" not in err


def test_only_the_chosen_agents_variable_is_read(home: Path, monkeypatch: pytest.MonkeyPatch,
                                                  capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".claude").mkdir()
    monkeypatch.setenv("DSH_HOME", ".")
    assert run(capsys, "install", "--agent", "claude")[0] == 0
    code, _, err = run(capsys, "install", "--agent", "dsh")
    assert code == 1 and "DSH_HOME" in err


def test_a_relative_home_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                    capsys: pytest.CaptureFixture[str]) -> None:
    for name in ("CODEX_HOME", "DSH_HOME", "DSH_AGENTS_HOME", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", "relative-home")
    monkeypatch.chdir(tmp_path)
    code, _, err = run(capsys, "install", "--agent", "codex")
    assert code == 1 and "HOME" in err and not (tmp_path / "relative-home").exists()


def test_the_shared_directory_next_to_a_host_is_flagged(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for name in (".codex", ".agents"):
        (home / name).mkdir()
    run(capsys, "install", "--agent", "agents")
    assert "note:" not in run(capsys, "status")[1]
    code, out, _ = run(capsys, "install")
    assert code == 0 and "note:" in out and "two copies" in out
    result = json.loads(run(capsys, "status", "--json")[1])["result"]
    assert len(result["notes"]) == 1
    assert target(home, "agents").is_symlink()  # nothing is uninstalled for the user


def test_status_reports_every_state_and_its_json_shape(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".claude").mkdir()
    (home / ".codex").mkdir()
    run(capsys, "install", "--agent", "codex")
    code, out, _ = run(capsys, "status", "--json")
    assert code == 0
    targets = {entry["agent"]: entry for entry in json.loads(out)["result"]["targets"]}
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
    entry = json.loads(out)["result"]["targets"][0]
    assert code == 0 and json.loads(out)["status"] == "ok"
    assert entry["agent"] == "claude" and entry["action"] == "linked"
    assert entry["path"] == str(target(home, "claude"))
    assert [p for p in tree(tmp_path) if p not in before and not p.startswith("home/")] == []
    assert not (tmp_path / ".config").exists()


def test_a_relative_environment_override_is_refused(home: Path, monkeypatch: pytest.MonkeyPatch,
                                                    capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("CODEX_HOME", "relative/codex")
    code, _, err = run(capsys, "install", "--agent", "codex")
    assert code == 1 and "CODEX_HOME" in err and not os.path.exists("relative")


# --- a marker is data from the user's disk: it never decides which paths are touched ---


def _make_sentinels(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    (victim / "deep").mkdir(parents=True)
    (victim / "f").write_text("f")
    (victim / "deep" / "g").write_text("g")
    (tmp_path / "outside.txt").write_text("outside")


def _sentinels(tmp_path: Path) -> dict[str, str]:
    return {str(p.relative_to(tmp_path)): p.read_text() if p.is_file() else "dir"
            for p in sorted(tmp_path.rglob("*")) if "home" not in p.relative_to(tmp_path).parts}


def _tamper(destination: Path, files: object, **extra: object) -> None:
    (destination / MARKER).write_text(json.dumps({"files": files, **extra}))


@pytest.mark.parametrize("case", ["dotdot", "absolute", "via_link", "link_entry", "wrong_types", "bad_digest",
                                  "list", "empty_segment", "number"])
def test_a_tampered_marker_never_reaches_outside_the_skill_directory(
        case: str, home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".codex").mkdir()
    run(capsys, "install", "--agent", "codex", "--copy")
    destination = target(home, "codex")
    digest = hashlib.sha256(b"x").hexdigest()
    victim = tmp_path / "victim"
    _make_sentinels(tmp_path)
    guard = _sentinels(tmp_path)
    valid = json.loads((destination / MARKER).read_text())["files"]
    if case == "dotdot":
        _tamper(destination, {**valid, "../../victim/f": digest})
    elif case == "absolute":
        _tamper(destination, {**valid, str(victim / "f"): digest})
    elif case == "via_link":
        (destination / "sub").symlink_to(victim, target_is_directory=True)
        _tamper(destination, {**valid, "sub/f": digest, "sub/deep/g": digest})
    elif case == "link_entry":
        (destination / "extra.txt").symlink_to(tmp_path / "outside.txt")
        _tamper(destination, {**valid, "extra.txt": digest})
    elif case == "wrong_types":
        _tamper(destination, {"SKILL.md": 5})
    elif case == "bad_digest":
        _tamper(destination, {**valid, "other": "not-a-hash"})
    elif case == "list":
        _tamper(destination, ["SKILL.md"])
    elif case == "empty_segment":
        _tamper(destination, {**valid, "a//b": digest, "./x": digest})
    else:
        (destination / MARKER).write_text("3")
    for args in (("uninstall",), ("uninstall", "--force"), ("install", "--force"), ("install", "--copy", "--force")):
        run(capsys, *args, "--agent", "codex")
        assert _sentinels(tmp_path) == guard, (case, args)
        assert (victim / "f").read_text() == "f" and (victim / "deep" / "g").read_text() == "g"
        assert (tmp_path / "outside.txt").read_text() == "outside"
    if case == "link_entry":
        # a link entry the manifest names is removed as a link, never followed
        assert (tmp_path / "outside.txt").is_file()
    elif case not in ("via_link",):
        # an invalid marker makes the directory someone else's: refused, files kept
        assert run(capsys, "uninstall", "--force", "--agent", "codex")[0] == 1
        assert (destination / "SKILL.md").is_file()


def test_a_manifest_key_through_a_linked_subdirectory_is_not_followed(
        home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".codex").mkdir()
    run(capsys, "install", "--agent", "codex", "--copy")
    destination = target(home, "codex")
    _make_sentinels(tmp_path)
    guard = _sentinels(tmp_path)
    (destination / "sub").symlink_to(tmp_path / "victim", target_is_directory=True)
    valid = json.loads((destination / MARKER).read_text())["files"]
    _tamper(destination, {**valid, "sub/f": hashlib.sha256(b"f").hexdigest()})
    code, _, err = run(capsys, "uninstall", "--force", "--agent", "codex")
    assert _sentinels(tmp_path) == guard
    assert code == 0 and not (destination / "SKILL.md").exists()
    assert (destination / "sub").is_symlink()  # a link we did not write is left where it is


def test_a_copy_is_never_written_through_a_linked_subdirectory(
        home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    packaged = tmp_path / "packaged"
    (packaged / "sub").mkdir(parents=True)
    (packaged / "SKILL.md").write_text("---\nname: looper-skill\ndescription: d\n---\n")
    (packaged / "sub" / "more.md").write_text("more")
    monkeypatch.setattr(loopercli, "_skill_directory", lambda: packaged)
    (home / ".codex").mkdir()
    assert run(capsys, "install", "--agent", "codex", "--copy")[0] == 0
    destination = target(home, "codex")
    assert (destination / "sub" / "more.md").read_text() == "more"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    (destination / "sub" / "more.md").unlink()
    (destination / "sub").rmdir()
    (destination / "sub").symlink_to(outside, target_is_directory=True)
    before = (destination / "SKILL.md").read_text()
    for args in (("install", "--copy", "--force"), ("install", "--copy")):
        code, _, err = run(capsys, *args, "--agent", "codex")
        assert code == 1 and "error:" in err, args
        assert sorted(p.name for p in outside.iterdir()) == ["keep.txt"]
        assert (destination / "SKILL.md").read_text() == before


def test_a_link_request_that_cannot_empty_the_copy_is_refused_not_turned_into_a_copy(
        home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".codex").mkdir()
    run(capsys, "install", "--agent", "codex", "--copy")
    destination = target(home, "codex")
    (destination / "SKILL.md").unlink()  # a copy that only lacks a file
    destination.chmod(0o500)  # nothing in it can be removed
    try:
        code, out, err = run(capsys, "install", "--agent", "codex", "--force")
        assert code == 1 and "linked" not in out and "could not" in err
        assert not destination.is_symlink() and (destination / MARKER).is_file()
    finally:
        destination.chmod(0o700)
    # when it can be removed, the result is a link, and the report says so
    code, out, _ = run(capsys, "install", "--agent", "codex", "--force")
    assert code == 0 and destination.is_symlink() and "linked" in out


# --- nothing is half done: check first, report what failed, keep the marker ---


def _snapshot(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): f"link:{os.readlink(p)}" if p.is_symlink()
            else p.read_text() if p.is_file() else "dir" for p in sorted(root.rglob("*"))}


@contextlib.contextmanager
def read_only(directory: Path):
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    mode = directory.stat().st_mode & 0o777
    directory.chmod(0o500)
    try:
        yield
    finally:
        directory.chmod(mode)


@pytest.fixture
def packaged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A packaged skill the test may change, with a file in a subdirectory."""
    root = tmp_path / "packaged"
    (root / "sub").mkdir(parents=True)
    (root / "SKILL.md").write_text("---\nname: looper-skill\ndescription: d\n---\n")
    (root / "sub" / "more.md").write_text("more")
    monkeypatch.setattr(loopercli, "_skill_directory", lambda: root)
    return root


def copied(home: Path, capsys: pytest.CaptureFixture[str], agent: str = "codex") -> Path:
    (home / f".{agent}").mkdir(exist_ok=True)
    assert run(capsys, "install", "--agent", agent, "--copy")[0] == 0
    return target(home, agent)


def one(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict]:
    code, out, _ = run(capsys, *args, "--json")
    return code, json.loads(out)["result"]["targets"][0]


@pytest.mark.parametrize("agent", ["claude", "codex", "dsh"])
def test_a_stale_copy_is_refreshed_in_place_even_when_the_skills_directory_is_read_only(
        agent: str, home: Path, packaged: Path, capsys: pytest.CaptureFixture[str]) -> None:
    destination = copied(home, capsys, agent)
    (packaged / "SKILL.md").write_text("new release")
    (packaged / "sub" / "more.md").unlink()
    (packaged / "sub" / "other.md").write_text("other")
    inode = destination.stat().st_ino
    with read_only(destination.parent):
        code, entry = one(capsys, "install", "--agent", agent, "--copy")
    assert code == 0 and entry["action"] == "copied"
    assert destination.stat().st_ino == inode
    assert (destination / "SKILL.md").read_text() == "new release"
    assert tree(destination) == [MARKER, "SKILL.md", "sub", "sub/other.md"]
    code, entry = one(capsys, "status", "--agent", agent)
    assert entry["state"] == "copied" and entry["stale"] is False


@pytest.mark.parametrize("args", [("uninstall",), ("uninstall", "--force"), ("install",)])
def test_a_directory_that_cannot_be_removed_leaves_the_copy_intact(
        args: tuple[str, ...], home: Path, packaged: Path, capsys: pytest.CaptureFixture[str]) -> None:
    destination = copied(home, capsys)
    before = _snapshot(destination)
    with read_only(destination.parent):
        code, out, err = run(capsys, *args, "--agent", "codex")
        assert code == 1 and "could not" in err and str(destination.parent) in err, out
        assert _snapshot(destination) == before
    code, entry = one(capsys, "status", "--agent", "codex")
    assert entry["state"] == "copied"


def test_a_directory_kept_for_the_users_files_does_not_need_a_writable_skills_directory(
        home: Path, packaged: Path, capsys: pytest.CaptureFixture[str]) -> None:
    destination = copied(home, capsys)
    (destination / "notes.txt").write_text("mine")
    with read_only(destination.parent):
        code, entry = one(capsys, "uninstall", "--agent", "codex", "--force")
    assert code == 0 and entry["action"] == "removed" and "other files" in entry["message"]
    assert tree(destination) == ["notes.txt"]


@pytest.mark.parametrize("locked", [".", "sub"])
@pytest.mark.parametrize("args", [("uninstall",), ("install",), ("install", "--copy")])
def test_a_read_only_directory_in_the_copy_is_reported_and_nothing_is_changed(
        locked: str, args: tuple[str, ...], home: Path, packaged: Path,
        capsys: pytest.CaptureFixture[str]) -> None:
    destination = copied(home, capsys)
    (packaged / "SKILL.md").write_text("new release")  # so install --copy has something to do
    before = _snapshot(destination)
    with read_only(destination / locked):
        code, entry = one(capsys, *args, "--agent", "codex")
        assert code == 1 and entry["action"] == "refused" and "could not" in entry["message"]
        assert _snapshot(destination) == before


@pytest.mark.parametrize("args", [("uninstall",), ("uninstall", "--force"), ("install",)])
def test_a_link_in_a_read_only_skills_directory_is_refused_cleanly(
        args: tuple[str, ...], home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".codex").mkdir()
    run(capsys, "install", "--agent", "codex")
    link = target(home, "codex")
    extra = ("--copy",) if args == ("install",) else ()
    with read_only(link.parent):
        code, entry = one(capsys, *args, *extra, "--agent", "codex")
        assert code == 1 and entry["action"] == "refused" and entry["state"] == "linked"
        assert link.is_symlink()


def _fail(monkeypatch: pytest.MonkeyPatch, method: str, victim: Path) -> None:
    """A failure no check can foresee: ``Path.<method>`` raises for ``victim`` only."""
    real = getattr(Path, method)

    def broken(self: Path, *args: object, **kwargs: object):
        if self == victim:
            raise PermissionError(1, "Operation not permitted", str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, method, broken)


@pytest.mark.parametrize("victim", ["SKILL.md", "sub/more.md", "sub", MARKER, "."])
@pytest.mark.parametrize("operation", ["uninstall", "install"])
def test_an_item_that_fails_to_be_removed_is_reported_and_the_marker_is_kept(
        operation: str, victim: str, home: Path, packaged: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    destination = copied(home, capsys)
    item = destination / victim
    with monkeypatch.context() as patch:
        _fail(patch, "rmdir" if victim in ("sub", ".") else "unlink", item)
        code, out, err = run(capsys, operation, "--agent", "codex", "--json")
    entry = json.loads(out)["result"]["targets"][0]
    assert code == 1 and entry["action"] == "failed" and entry["state"] != "not_installed"
    assert str(item) in entry["message"] and str(item) in err
    assert json.loads(out)["error"]["code"] == "skill_failed"
    assert (destination / MARKER).is_file() and not destination.is_symlink()
    code, entry = one(capsys, "status", "--agent", "codex")
    assert entry["owned"] is True  # still recognised, so it can be finished
    assert run(capsys, "uninstall", "--agent", "codex", "--force")[0] == 0
    assert not destination.exists()


@pytest.mark.parametrize("victim", ["SKILL.md", "sub/new.md", "sub/more.md"])
def test_a_refresh_that_fails_midway_is_reported_and_the_copy_stays_ours(
        victim: str, home: Path, packaged: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    destination = copied(home, capsys)
    (packaged / "SKILL.md").write_text("new release")
    (packaged / "sub" / "new.md").write_text("new")
    if victim == "sub/more.md":
        (packaged / "sub" / "more.md").unlink()  # obsolete: the removal is what fails
    with monkeypatch.context() as patch:
        _fail(patch, "unlink" if victim == "sub/more.md" else "write_bytes", destination / victim)
        code, entry = one(capsys, "install", "--agent", "codex", "--copy")
    assert code == 1 and entry["action"] == "failed" and str(destination / victim) in entry["message"]
    assert entry["owned"] is True and (destination / MARKER).is_file()
    assert run(capsys, "install", "--agent", "codex", "--copy", "--force")[0] == 0
    assert one(capsys, "status", "--agent", "codex")[1]["state"] == "copied"
    assert run(capsys, "uninstall", "--agent", "codex")[0] == 0
    assert not destination.exists()


def test_a_first_copy_that_fails_leaves_nothing_behind(home: Path, packaged: Path, monkeypatch: pytest.MonkeyPatch,
                                                       capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".codex").mkdir()
    real = Path.write_bytes

    def broken(self: Path, data: bytes) -> int:
        if self.name == "more.md" and home in self.parents:
            raise OSError(28, "No space left on device", str(self))
        return real(self, data)

    monkeypatch.setattr(Path, "write_bytes", broken)
    code, entry = one(capsys, "install", "--agent", "codex", "--copy")
    assert code == 1 and entry["action"] == "failed" and "more.md" in entry["message"]
    assert entry["state"] == "not_installed" and list(target(home, "codex").parent.iterdir()) == []


@pytest.mark.parametrize("case", ["directory_for_file", "file_for_directory", "empty_directory_for_file"])
def test_a_file_and_directory_mismatch_is_refused_before_anything_changes(
        case: str, home: Path, packaged: Path, capsys: pytest.CaptureFixture[str]) -> None:
    destination = copied(home, capsys)
    if case == "file_for_directory":
        (destination / "sub" / "more.md").unlink()
        (destination / "sub").rmdir()
        (destination / "sub").write_text("mine")
    else:
        (destination / "SKILL.md").unlink()
        (destination / "SKILL.md").mkdir()
        if case == "directory_for_file":
            (destination / "SKILL.md" / "mine.txt").write_text("mine")
    before = _snapshot(destination)
    code, entry = one(capsys, "install", "--agent", "codex", "--copy", "--force")
    assert code == 1 and entry["action"] == "refused" and "could not" in entry["message"]
    assert _snapshot(destination) == before and (destination / MARKER).is_file()


def test_a_release_may_turn_a_file_into_a_directory_and_back(home: Path, packaged: Path,
                                                             capsys: pytest.CaptureFixture[str]) -> None:
    destination = copied(home, capsys)
    (packaged / "sub" / "more.md").unlink()
    (packaged / "sub").rmdir()
    (packaged / "sub").write_text("now a file")
    assert run(capsys, "install", "--agent", "codex", "--copy")[0] == 0
    assert (destination / "sub").read_text() == "now a file"
    (packaged / "sub").unlink()
    (packaged / "sub").mkdir()
    (packaged / "sub" / "more.md").write_text("a directory again")
    assert run(capsys, "install", "--agent", "codex", "--copy")[0] == 0
    assert (destination / "sub" / "more.md").read_text() == "a directory again"
    assert one(capsys, "status", "--agent", "codex")[1]["state"] == "copied"


def test_a_users_file_where_a_release_adds_one_is_not_overwritten(home: Path, packaged: Path,
                                                                  capsys: pytest.CaptureFixture[str]) -> None:
    destination = copied(home, capsys)
    (destination / "added.md").write_text("mine")
    (packaged / "added.md").write_text("from the release")
    before = _snapshot(destination)
    code, entry = one(capsys, "install", "--agent", "codex", "--copy", "--force")
    assert code == 1 and entry["action"] == "refused" and "added.md" in entry["message"]
    assert _snapshot(destination) == before


@pytest.mark.parametrize("how", ["refused", "raises"])
def test_all_reports_every_target_when_one_cannot_be_changed(
        how: str, home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    for agent in ("claude", "codex", "dsh"):
        (home / f".{agent}").mkdir()
    run(capsys, "install")
    broken = target(home, "codex")
    with monkeypatch.context() as patch:
        if how == "raises":
            _fail(patch, "unlink", broken)
            code, out, err = run(capsys, "uninstall", "--json")
        else:
            with read_only(broken.parent):
                code, out, err = run(capsys, "uninstall", "--json")
    targets = {entry["agent"]: entry for entry in json.loads(out)["result"]["targets"]}
    assert code == 1 and "codex" in err and "Traceback" not in err
    assert targets["claude"]["action"] == targets["dsh"]["action"] == "removed"
    assert targets["codex"]["action"] in ("refused", "failed") and targets["codex"]["state"] == "linked"
    assert broken.is_symlink() and not target(home, "claude").exists() and not target(home, "dsh").exists()


def test_all_still_reports_its_changes_when_an_untouched_target_cannot_be_looked_at(
        home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".codex").mkdir()
    monkeypatch.setenv("DSH_AGENTS_HOME", "relative")  # install --agent all does not write there
    code, out, _ = run(capsys, "install")
    assert code == 0 and "linked" in out and target(home, "codex").is_symlink()


@pytest.mark.parametrize("copy", [(), ("--copy",)])
def test_a_linked_skills_directory_is_followed(copy: tuple[str, ...], home: Path, tmp_path: Path, packaged: Path,
                                               capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".codex").mkdir()
    dotfiles = tmp_path / "dotfiles"
    dotfiles.mkdir()
    (home / ".codex" / "skills").symlink_to(dotfiles, target_is_directory=True)
    assert run(capsys, "install", "--agent", "codex", *copy)[0] == 0
    assert (dotfiles / "looper-skill" / "SKILL.md").is_file()
    (packaged / "SKILL.md").write_text("new release")
    assert run(capsys, "install", "--agent", "codex", *copy)[0] == 0
    assert (dotfiles / "looper-skill" / "SKILL.md").read_text() == "new release"
    assert run(capsys, "uninstall", "--agent", "codex")[0] == 0
    assert list(dotfiles.iterdir()) == [] and (home / ".codex" / "skills").is_symlink()


def test_a_linked_directory_below_the_skill_is_refused(home: Path, tmp_path: Path, packaged: Path,
                                                       capsys: pytest.CaptureFixture[str]) -> None:
    destination = copied(home, capsys)
    moved = tmp_path / "moved"
    (destination / "sub").rename(moved)
    (destination / "sub").symlink_to(moved, target_is_directory=True)
    (packaged / "sub" / "more.md").write_text("new release")
    before = _snapshot(destination)
    code, entry = one(capsys, "install", "--agent", "codex", "--copy", "--force")
    assert code == 1 and entry["action"] == "refused" and "is a link" in entry["message"]
    assert _snapshot(destination) == before and (moved / "more.md").read_text() == "more"


@pytest.mark.darwin_kernel
@pytest.mark.skipif(not hasattr(os, "chflags"), reason="file flags are a BSD and macOS feature")
def test_an_immutable_file_is_found_before_anything_is_removed(home: Path, packaged: Path,
                                                               capsys: pytest.CaptureFixture[str]) -> None:
    destination = copied(home, capsys)
    before = _snapshot(destination)
    os.chflags(destination / "sub" / "more.md", stat.UF_IMMUTABLE)
    try:
        code, entry = one(capsys, "uninstall", "--agent", "codex")
        assert code == 1 and entry["action"] == "refused" and "more.md" in entry["message"]
        assert _snapshot(destination) == before
    finally:
        os.chflags(destination / "sub" / "more.md", 0)


def test_a_marker_that_cannot_be_replaced_is_reported_and_leaves_no_temporary_file(
        home: Path, packaged: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    destination = copied(home, capsys)
    (packaged / "SKILL.md").write_text("new release")

    def broken(source: object, destination: object) -> None:
        raise PermissionError(1, "Operation not permitted")

    with monkeypatch.context() as patch:
        patch.setattr(loopercli.os, "replace", broken)
        code, entry = one(capsys, "install", "--agent", "codex", "--copy")
    assert code == 1 and entry["action"] == "failed" and MARKER in entry["message"]
    assert tree(destination) == [MARKER, "SKILL.md", "sub", "sub/more.md"]


@pytest.mark.parametrize("before", [(), ("--copy",)])
def test_a_failure_after_the_old_install_was_removed_says_so(
        before: tuple[str, ...], home: Path, packaged: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".codex").mkdir()
    run(capsys, "install", "--agent", "codex", *before)
    with monkeypatch.context() as patch:
        if before:  # copy to link
            _fail(patch, "symlink_to", target(home, "codex"))
            code, entry = one(capsys, "install", "--agent", "codex")
        else:  # link to copy
            _fail(patch, "mkdir", target(home, "codex").parent / f".looper-skill.{os.getpid()}.tmp")
            code, entry = one(capsys, "install", "--agent", "codex", "--copy")
    assert code == 1 and entry["action"] == "failed" and entry["state"] == "not_installed"
    assert "was removed" in entry["message"]


def test_a_first_install_into_a_read_only_skills_directory_is_refused(
        home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    skills = home / ".codex" / "skills"
    skills.mkdir(parents=True)
    with read_only(skills):
        code, entry = one(capsys, "install", "--agent", "codex")
    assert code == 1 and entry["action"] == "refused" and list(skills.iterdir()) == []


@pytest.mark.parametrize("key", ["SKILL.md", "added.md"])
def test_a_link_inside_the_copy_is_handled_as_a_file(key: str, home: Path, tmp_path: Path, packaged: Path,
                                                    capsys: pytest.CaptureFixture[str]) -> None:
    destination = copied(home, capsys)
    outside = tmp_path / "outside"
    outside.mkdir()
    (destination / key).unlink(missing_ok=True)
    (destination / key).symlink_to(outside, target_is_directory=True)
    (packaged / "added.md").write_text("from the release")
    code, entry = one(capsys, "install", "--agent", "codex", "--copy", "--force")
    if key == "SKILL.md":  # one install wrote: replaced, as a link, never followed
        assert code == 0 and not (destination / key).is_symlink()
    else:  # the user's own: kept
        assert code == 1 and entry["action"] == "refused" and (destination / key).is_symlink()
    assert list(outside.iterdir()) == []


def test_a_first_copy_whose_marker_cannot_be_written_leaves_nothing_behind(
        home: Path, packaged: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".codex").mkdir()

    def broken(source: object, destination: object) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(loopercli.os, "replace", broken)
        code, entry = one(capsys, "install", "--agent", "codex", "--copy")
    assert code == 1 and entry["action"] == "failed" and MARKER in entry["message"]
    assert list(target(home, "codex").parent.iterdir()) == []
