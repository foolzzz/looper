"""The commands that run ``git_safe`` without ``looper serve``: ``looper doctor``, ``looper leads eval-export`` and
the eval runners (``evals.prompt_regression``, ``evals.advisor_acceptance``).

On a default installation (nothing recorded, the switch off) each runs git exactly as without the jail. The two
``looper`` commands read the switch and the record from their database first and confine what ``looper serve`` would;
the eval runners read neither. An unknown answer confines inside ``looper serve`` only. All data is synthetic.
"""

from __future__ import annotations

import asyncio
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import asyncpg
import pytest

from evals.prompt_regression import runner
from looper import cli, ops_config
from looper.agents import (git_confinement, git_jail, git_safe, self_check, service, step_workspaces,
                           task_conversations_settings, task_manager_sandbox)
from looper.db.connection import ensure_schema
from tests import leads_support as sup, subscription_support as stream
from tests.db_support import DSN
from tests.test_git_jail import make_repo, plain, world  # noqa: F401 (``world``: fixture)

needs_database = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


@pytest.fixture(autouse=True)
def command_process(world, monkeypatch):
    """A process that is not ``looper serve`` and has read nothing."""
    monkeypatch.setattr(git_confinement, "_serving", False)
    monkeypatch.setattr(git_confinement, "_roots", None)
    monkeypatch.setattr(task_conversations_settings, "_manager_answers", False)
    monkeypatch.setattr(git_jail, "ENABLED", True)  # so that the decision is what is tested, on every platform
    monkeypatch.delenv("LOOPER_AGENT_RUN", raising=False)


@pytest.fixture
def jailed(monkeypatch) -> list[str]:
    """The directories of the commands that were to run under the jail; ``env`` stands in for ``sandbox-exec``."""
    seen: list[str] = []
    real = git_safe._jailed

    def spy(command, directory, **profile):
        seen.append(str(directory))
        return real(command, directory, **profile)

    monkeypatch.setattr(git_jail, "SANDBOX_EXEC", "/usr/bin/env")
    monkeypatch.setattr(git_jail, "profile", lambda *args, **kwargs: "")
    monkeypatch.setattr(git_jail, "wrap", lambda command, profile_text: ["/usr/bin/env", *command])
    monkeypatch.setattr(git_safe, "_jailed", spy)
    return seen


@pytest.fixture
def started(monkeypatch) -> list[tuple[list[str], dict | None]]:
    """The argv and environment of every process started."""
    commands: list[tuple[list[str], dict | None]] = []
    real = subprocess.Popen.__init__

    def spy(self, args, *rest, **kwargs):
        commands.append(([str(part) for part in args], kwargs.get("env")))
        real(self, args, *rest, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", spy)
    return commands


def differences(main, here) -> list:
    """Where two lists of started processes differ: the positions' argv and the environment names that changed."""
    found = [("count", len(main), len(here))] if len(main) != len(here) else []
    for number, ((argv, env), (other_argv, other_env)) in enumerate(zip(main, here)):
        changed = sorted(name for name in {*(env or {}), *(other_env or {})}
                         if (env or {}).get(name) != (other_env or {}).get(name))
        if argv != other_argv or changed:
            found.append((number, argv[-6:], other_argv[-6:], changed))
    return found


def db_call(url, call):
    async def run():
        conn = await asyncpg.connect(url)
        try:
            return await call(conn)
        finally:
            await conn.close()
    return asyncio.run(run())


@pytest.fixture
def schema():
    """A URL whose search path is a new, empty schema."""
    name = f"git_entry_{uuid.uuid4().hex}"
    db_call(DSN, lambda conn: conn.execute(f'CREATE SCHEMA "{name}"'))
    parts = urlsplit(DSN)
    try:
        yield urlunsplit(parts._replace(query=urlencode([*parse_qsl(parts.query), ("search_path", name)])))
    finally:
        db_call(DSN, lambda conn: conn.execute(f'DROP SCHEMA "{name}" CASCADE'))


@pytest.fixture
def database(schema):
    db_call(schema, ensure_schema)
    return schema


def write_config(world: Path, url: str) -> Path:
    config = world / "server.toml"
    config.write_text(f'[database]\nurl = "{url}"\n')
    config.chmod(0o600)
    return config


def setting(url: str, key: str) -> None:
    db_call(url, lambda conn: conn.execute("INSERT INTO system_settings (key, value) VALUES ($1, 'true')", key))


def make_required(url: str, why: str, repo: Path) -> None:
    if why == "recorded":
        db_call(url, lambda conn: conn.execute(
            "INSERT INTO task_manager_direct_roots (work_dir, project_id, task_id) VALUES ($1, 'p', 't')", str(repo)))
    else:
        setting(url, task_conversations_settings.MANAGER_ANSWERS_KEY)


# --- looper doctor ---


@pytest.fixture
def doctor(world, database, monkeypatch):
    """``looper doctor`` with only its step worktree check real, over one project that uses step worktrees."""
    repo = make_repo(world / "project")
    db_call(database, lambda conn: conn.execute(
        "INSERT INTO projects (id, name, work_dir, step_workspaces, task_workspaces) "
        "VALUES ('p', 'synthetic', $1, 'worktree', 'in_place')", str(repo)))
    ok = self_check.Check("stub", "stub", self_check.OK, "")

    def answer(value):
        async def later(*args, **kwargs):
            return value
        return later

    for name in ("check_codex_login", "check_grok_login", "check_cursor_login", "check_coco_login",
                 "check_lark_cli", "check_git", "check_projects_root"):
        monkeypatch.setattr(self_check, name, lambda *args, **kwargs: ok)
    monkeypatch.setattr(self_check, "check_claude", lambda *args: [])
    monkeypatch.setattr(self_check, "check_pg_dump", lambda *args: (ok, None))
    for name in ("check_ttadk", "llmrec_check", "gateway_check"):
        monkeypatch.setattr(self_check, name, answer(ok))
    monkeypatch.setattr(self_check, "provider_limit_checks_for_database", answer([]))
    monkeypatch.setattr(service, "doctor_check", lambda: ok)
    ops = ops_config.load(ops_config.Flags(config=str(write_config(world, database)),
                                           runtime_root=str(world / "runtime")))

    def run() -> int:
        git_safe._memo.clear()
        step_workspaces._sizes.clear()
        monkeypatch.setattr(step_workspaces, "_version", None)
        return self_check.doctor(ops)

    return repo, database, run


@needs_database
def test_doctor_on_a_default_installation_runs_git_as_without_the_jail(doctor, started, capsys, monkeypatch):
    _, _, run = doctor
    found = []
    for enabled in (False, True):
        monkeypatch.setattr(git_jail, "ENABLED", enabled)
        started.clear()
        code = run()
        found.append((code, capsys.readouterr().out, list(started)))
    assert differences(found[0][2], found[1][2]) == []
    assert found[0][:2] == found[1][:2]
    assert "Step worktrees" in found[1][1] and "main, " in found[1][1]
    assert found[1][2] and {command[0] for command, _ in found[1][2]} == {"git"}


@needs_database
@pytest.mark.parametrize("why", ["recorded", "switch_on"])
def test_doctor_confines_what_serve_would(why, doctor, jailed):
    repo, url, run = doctor
    make_required(url, why, repo)
    run()
    assert str(repo) in jailed


@needs_database
def test_the_checks_serve_runs_do_not_replace_what_it_has_read(doctor, world, database):
    repo, url, _ = doctor
    git_confinement.set_roots([(str(repo), None, None)])
    ops = ops_config.load(ops_config.Flags(config=str(world / "server.toml"), runtime_root=str(world / "runtime")))
    asyncio.run(self_check.run_checks(ops))
    assert git_confinement._roots == ((str(repo), None, None),)


# --- looper leads eval-export ---


@pytest.fixture
def export(world, database):
    """``looper leads eval-export`` of one lead into an ignored directory of a repository."""
    repo = make_repo(world / "project")
    (repo / ".gitignore").write_text("runs/\n")
    (repo / "runs").mkdir()
    setting(database, "leads.enabled")

    async def seed(conn):
        await stream.source(conn)
        await stream.person(conn, "ou_synthetic", "示例同事")
        event = await stream.add(conn, "Synthetic source", sender="ou_synthetic",
                                 sent_at=datetime.now(timezone.utc) - timedelta(hours=1),
                                 chat_id="oc_synthetic", chat_name="示例讨论")
        await sup.lead(conn, [event], people=[("ou_synthetic", "sender")])

    db_call(database, seed)
    config = write_config(world, database)

    def run(out: str = "runs/set.jsonl") -> int:
        git_safe._memo.clear()
        return cli.main(["leads", "eval-export", "--out", str(repo / out), "--sample", "1",
                         "--config", str(config), "--runtime-root", str(world / "runtime")])

    return repo, database, run


@needs_database
@pytest.mark.parametrize("out, code", [("runs/set.jsonl", 0), ("set.jsonl", 4)], ids=["written", "committable"])
def test_eval_export_on_a_default_installation_runs_git_as_without_the_jail(out, code, export, started, capsys,
                                                                             monkeypatch):
    repo, _, run = export
    found = []
    for enabled in (False, True):
        monkeypatch.setattr(git_jail, "ENABLED", enabled)
        started.clear()
        result = run(out)
        found.append((result, capsys.readouterr(), list(started)))
    assert differences(found[0][2], found[1][2]) == []
    assert found[0][:2] == found[1][:2]
    assert found[1][0] == code
    assert found[1][2] and {command[0] for command, _ in found[1][2]} == {"git"}


@needs_database
@pytest.mark.parametrize("why", ["recorded", "switch_on"])
def test_eval_export_confines_what_serve_would(why, export, jailed):
    repo, url, run = export
    make_required(url, why, repo)
    assert run() == 0
    assert str(repo) in jailed


@needs_database
def test_eval_export_runs_no_git_without_the_record(export, started, monkeypatch):
    _, _, run = export

    async def unreadable(*args, **kwargs):
        raise asyncpg.InsufficientPrivilegeError("synthetic")

    monkeypatch.setattr(git_confinement.store, "roots", unreadable)
    started.clear()
    assert run() == 6
    assert started == []


@needs_database
def test_a_database_serve_has_not_upgraded_has_nothing_recorded(schema, world):
    ops = ops_config.load(ops_config.Flags(config=str(write_config(world, schema)),
                                           runtime_root=str(world / "runtime")))
    db_call(schema, lambda conn: git_confinement.load_for_command(ops, conn))
    assert git_confinement._roots == () and not task_conversations_settings.manager_answers()


# --- The eval runners ---


def test_the_eval_runners_run_git_as_without_the_jail(world, started, monkeypatch):
    work = make_repo(world / "work")
    found = []
    for enabled in (False, True):
        monkeypatch.setattr(git_jail, "ENABLED", enabled)
        git_safe._memo.clear()
        started.clear()
        directory = runner.write_notes(world / "notes", work, {"MEMORY.md": "synthetic\n"})
        found.append((directory, list(started)))
    assert differences(found[0][1], found[1][1]) == []
    assert found[0][0] == found[1][0]
    assert found[1][1] and {command[0] for command, _ in found[1][1]} == {"git"}


# --- Unknown confines in serve only ---


@pytest.mark.parametrize("unknown", ["not_read", "no_repository", "unreadable_link", "no_directory"])
@pytest.mark.parametrize("serving", [False, True])
def test_an_unknown_answer_confines_in_serve_only(unknown, serving, world):
    repo, directory = make_repo(world / "project"), world / "other"
    directory.mkdir()
    if serving:
        git_confinement.serving()
    if unknown != "not_read":
        git_confinement.set_roots([(str(repo), None, None)])
    if unknown == "unreadable_link":
        (directory / ".git").write_text("not a link\n")
    assert git_confinement.required(None if unknown == "no_directory" else directory) is serving


@pytest.mark.parametrize("place", ["bare_inside", "broken_link_inside", "around", "workspace"])
def test_a_command_still_confines_what_is_recorded_when_the_layout_cannot_be_told(place, world):
    repo = make_repo(world / "outer" / "project")
    if place == "bare_inside":
        directory = repo / "bare"
        plain(repo, "init", "-q", "--bare", str(directory))
    elif place == "broken_link_inside":
        directory = repo / "sub"
        directory.mkdir()
        (directory / ".git").write_text("not a link\n")
    elif place == "around":
        directory = world / "outer"
    else:
        directory = world / "runtime" / ".local" / "verification" / "clone"
        directory.mkdir(parents=True)
    git_confinement.set_roots([(str(repo), None, None)])
    assert git_confinement.required(directory)


def test_serve_says_it_is_serving_before_it_reads_the_record():
    source = (Path(git_confinement.__file__).parent / "serve.py").read_text()
    assert source.index("git_confinement.serving()") < source.index("git_confinement.load()")


# --- The self-check names a filter that would refuse every confined command ---


def _global_config(world: Path, monkeypatch, text: str) -> None:
    config = world / "gitconfig"
    config.write_text(text)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))


@pytest.mark.parametrize("required, refused", [("", True), ("\trequired = false\n", True),
                                               ("\trequired = true\n", False)])
def test_the_self_check_reports_a_filter_that_is_not_required(required, refused, world, monkeypatch):
    _global_config(world, monkeypatch, f'[filter "lfsish"]\n\tclean = cat\n{required}')
    monkeypatch.setattr(task_manager_sandbox.sys, "platform", "darwin")
    monkeypatch.setattr(git_jail, "self_check", lambda: None)
    problem = task_manager_sandbox.platform_problem()
    if refused:
        assert "does not start" in problem and "not required (lfsish)" in problem
    else:
        assert problem is None


def test_the_self_check_reports_a_configuration_it_cannot_read(world, monkeypatch):
    _global_config(world, monkeypatch, "[filter\n")
    assert "could not be read" in git_safe.operator_filter_problem()
