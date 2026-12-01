"""Verification work is observed through the pool's normal result path."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import py_compile
import shutil
import subprocess
import sys
import venv
from types import SimpleNamespace
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from looper.agents import git_confinement
from looper.agents import git_safe
from looper.agents.bus import MessageBus
from looper.agents.message import MessageEnvelope, MessageType, planner_address, worker_address
from looper.agents.runtimes import ADAPTERS
from looper.agents.runtimes.claude_code import ClaudeCodeRuntime
from looper.agents.runtimes.channel import RunStartError
from looper.agents.tiers import worker
from tests.run_handle_support import ScriptedRun
from tests.runtime_model_helpers import builtin_launch


@pytest.fixture(autouse=True)
def _nothing_recorded(monkeypatch):
    """As on a default installation: Looper's git is not confined. These tests put checkouts outside a runtime
    root (``tests/test_git_jail.py`` has the verification clone under the jail)."""
    monkeypatch.setattr(git_confinement, "_roots", ())


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                          text=True, timeout=5).stdout.strip()


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("change", ["reported_change", "reported_deletion", "head", "dirty",
                                   "modified", "staged", "untracked", "committed", "deleted", "none", "nongit"])
def test_verification_guard_on_pool_result(tmp_path, monkeypatch, agent_db, enabled, change):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    root = tmp_path / "work"
    root.mkdir()
    if change != "nongit":
        _git(root, "init")
        _git(root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "--allow-empty", "-m", "seed")
        before_head = _git(root, "rev-parse", "HEAD")
    if change in {"modified", "staged", "untracked", "committed", "deleted"}:
        (root / "existing.txt").write_text("original\n")
        if change != "untracked":
            _git(root, "add", "existing.txt")
            _git(root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", "file")
            before_head = _git(root, "rev-parse", "HEAD")
            (root / "existing.txt").write_text("developer's uncommitted work\n")
            if change == "staged":
                _git(root, "add", "existing.txt")
    report = {"status": "completed", "summary": "Checked the result.", "changed_files": {}, "deleted_files": []}
    if change == "reported_change":
        (root / "result.txt").write_text("already exists")
        report["changed_files"] = {"result.txt": "updated"}
    if change == "reported_deletion":
        report["deleted_files"] = ["deleted.txt"]
    before_status = _git(root, "status", "--porcelain") if change != "nongit" else None
    before_index = _git(root, "diff", "--cached") if change != "nongit" else None
    before_files = {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()}
    run = ScriptedRun([{"type": "result", "subtype": "success", "is_error": False,
                        "result": json.dumps(report)}], hold=True)
    launches = []

    class Runtime(ClaudeCodeRuntime):
        hosts_runs = True

        def hosted_run(self, executable, **kwargs):
            launches.append(kwargs)
            return run

    monkeypatch.setitem(ADAPTERS, "claude-code", Runtime())
    monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=replace(builtin_launch().settings)))
    monkeypatch.setattr(worker, "_load_settings", AsyncMock(return_value=worker.WorkerSettings(0, 0, "verify")))
    monkeypatch.setattr(worker, "load_task_limit", AsyncMock(return_value=1))

    async def scenario():
        runtime = tmp_path / "runtime"
        bus = MessageBus(runtime_root=runtime)
        results = []
        bus.subscribe_topic(MessageType.WORK_RESULT, results.append)
        pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=runtime)
        await pool.start(bus)
        try:
            item = MessageEnvelope.create(source=planner_address("t1"), target=worker_address("w1"),
                message_type=MessageType.WORK_ITEM,
                payload={"task_id": "s1", "parent_task_id": "t1", "instruction": "verify",
                         "verification": enabled, "context": {"work_dir": str(root)}})
            await pool._dispatch(item)
            task = pool._tasks["w1"]
            await run.started.wait()
            execution_root = Path(launches[-1]["cwd"])
            if change == "head":
                _git(execution_root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "--allow-empty", "-m", "moved")
            if change == "dirty":
                (execution_root / "unexpected.txt").write_text("changed during verification")
            if change in {"modified", "staged", "untracked"}:
                (execution_root / "existing.txt").write_text("silently rewritten by verifier\n")
                if change == "staged":
                    _git(execution_root, "add", "existing.txt")
                assert _git(execution_root, "status", "--porcelain") == before_status
            if change == "committed":
                (execution_root / "existing.txt").write_text("committed by verifier\n")
                _git(execution_root, "add", "existing.txt")
                _git(execution_root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", "verification")
            if change == "deleted":
                (execution_root / "existing.txt").unlink()
            run.release.set()
            await task
            result = results[0].payload
            violated = change in {"reported_change", "reported_deletion", "head", "dirty",
                                  "modified", "staged", "untracked", "committed", "deleted"}
            assert result["status"] == ("failed" if enabled and violated else "completed")
            if enabled:
                details = result["verification"]
                assert details["git"] == (change != "nongit")
                if change == "nongit":
                    assert details["limitation"] == "report_only"
                    assert "report only" in result["summary"]
                else:
                    assert details["head"] == before_head
                    assert len(details["status_sha256"]) == 64
                if violated:
                    assert result["failure"] == "verification_changed_code"
                    assert result["summary"].startswith("Verification changed the code:")
                    assert any("Verification changed the code" in call.kwargs["summary"]
                               for call in agent_db.insert_activity.await_args_list)
                    assert agent_db.finish_record.await_args.kwargs["status"] == "failed"
                    assert _git(execution_root, "rev-parse", "HEAD") == before_head
                    assert _git(execution_root, "status", "--porcelain") == before_status
                    assert _git(execution_root, "diff", "--cached") == before_index
                    assert {p.name: p.read_bytes() for p in execution_root.iterdir() if p.is_file()} == before_files
                    assert details["restored"] is True
                    if change in {"modified", "staged", "untracked"}:
                        # A new pool must reuse the original baseline, even if rollback later drifts.
                        await pool.stop()
                        (execution_root / "existing.txt").write_text("a dirty baseline must not become trusted\n")
                        pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=runtime)
                        await pool.start(bus)
                        await pool._dispatch(item)
                        await pool._tasks["w1"]
                        assert results[-1].payload["failure"] == "verification_changed_code"
                        assert results[-1].payload["status"] == "failed"
                        assert len(launches) == 1
                        assert (execution_root / "existing.txt").read_bytes() == before_files["existing.txt"]
                if change != "nongit":
                    assert _git(root, "rev-parse", "HEAD") == before_head
                    assert _git(root, "status", "--porcelain") == before_status
                    assert _git(root, "diff", "--cached") == before_index
                assert {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()} == before_files
            else:
                assert "verification" not in result
                assert "failure" not in result
        finally:
            await pool.stop()
            await bus.shutdown()

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("restore", [False, True])
def test_verification_rollback_in_linked_worktree(tmp_path, monkeypatch, restore):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init")
    (root / "tracked").write_bytes(b"original\0file")
    (root / "sub").mkdir()
    (root / "sub" / "nested").write_text("original nested file")
    _git(root, "add", "tracked", "sub/nested")
    _git(root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", "seed")
    tree = tmp_path / "step"
    _git(root, "worktree", "add", "--detach", str(tree))
    (tree / "tracked").write_bytes(b"staged\0work")
    _git(tree, "add", "tracked")
    (tree / "tracked").write_bytes(b"unstaged\0work")
    (tree / "new\nfile").write_bytes(b"untracked\0work")
    (tree / "link").symlink_to("tracked")
    pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path / "runtime")
    backup = pool._verification_backup("t1", "s1", str(tree))
    before = worker._verification_baseline(str(tree), backup)
    assert not before.get("error")
    (tree / "tracked").write_text("verifier edit")
    (tree / "new\nfile").unlink()
    (tree / "link").unlink()
    (tree / "link").write_text("replaced symlink")
    _git(tree, "add", "-A")
    _git(tree, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", "verification")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "nested").write_text("must survive rollback")
    shutil.rmtree(tree / "sub")
    (tree / "sub").symlink_to(outside, target_is_directory=True)
    if not restore:
        monkeypatch.setattr(worker, "_restore_verification", lambda *args: False)
    ctx = SimpleNamespace(verification=before, work_dir=str(tree), parent_task_id="t1", worker_id="w1", step_id="s1")
    monkeypatch.setattr(pool, "_activity", AsyncMock())
    result = asyncio.run(asyncio.wait_for(pool._verification_result(ctx, {"status": "completed"}), 10))
    assert result["failure"] == "verification_changed_code"
    assert result["verification"]["restored"] is restore
    assert (outside / "nested").read_text() == "must survive rollback"
    if restore:
        assert worker._verification_snapshot(str(tree)) == before
        assert (tree / "tracked").read_bytes() == b"unstaged\0work"
        assert (tree / "new\nfile").read_bytes() == b"untracked\0work"
        assert (tree / "link").is_symlink()
        assert (tree / "sub" / "nested").read_text() == "original nested file"
    else:
        new_pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path / "runtime")
        item = MessageEnvelope.create(source=planner_address("t1"), target=worker_address("w2"),
            message_type=MessageType.WORK_ITEM, payload={"parent_task_id": "t1", "task_id": "s1",
                "verification": True, "context": {"work_dir": str(tree)}})
        for step_id in ("s1", "new-verification-step"):
            attempt = replace(item, payload={**item.payload, "task_id": step_id})
            refused = asyncio.run(asyncio.wait_for(new_pool._prepare(attempt), 10))
            assert refused["failure"] == "verification_changed_code"
            assert refused["verification"]["restored"] is False


@pytest.fixture
def verification_runtime(monkeypatch, agent_db):
    launches = []
    runs = []

    class Runtime(ClaudeCodeRuntime):
        hosts_runs = True

        def hosted_run(self, executable, **kwargs):
            launches.append(kwargs)
            return runs[len(launches) - 1]

    monkeypatch.setitem(ADAPTERS, "claude-code", Runtime())
    monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=builtin_launch().settings))
    monkeypatch.setattr(worker, "_load_settings", AsyncMock(return_value=worker.WorkerSettings(0, 0, "verify")))
    monkeypatch.setattr(worker, "load_task_limit", AsyncMock(return_value=2))
    return runs, launches


def _completed_run(*, hold=True):
    return ScriptedRun([{"type": "result", "subtype": "success", "is_error": False,
                         "result": json.dumps({"status": "completed", "summary": "Checked.",
                                               "changed_files": {}, "deleted_files": []})}], hold=hold)


def _repo(root):
    root.mkdir()
    _git(root, "init")
    (root / "tracked").write_text("committed")
    _git(root, "add", "tracked")
    _git(root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", "seed")
    return root


def _item(root, run="v1", *, verification=True):
    return MessageEnvelope.create(source=planner_address("t1"), target=worker_address(run),
        message_type=MessageType.WORK_ITEM, payload={"parent_task_id": "t1", "task_id": run,
            "verification": verification, "context": {"work_dir": str(root)}})


def test_verification_copies_only_declared_runtime_state(tmp_path, monkeypatch, verification_runtime, agent_db):
    runs, launches = verification_runtime
    root = _repo(tmp_path / "repo")
    (root / ".gitignore").write_text(".env\nworkspace\nstaging/\nprivate/\n")
    (root / ".env").write_text("MODE=verification\n")
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / "fixture.json").write_text('{"ready": true}')
    (root / "workspace").symlink_to(linked, target_is_directory=True)
    (root / "staging").mkdir()
    (root / "staging" / "settings.json").write_text('{"mode": "staging"}')
    (root / "private").mkdir()
    (root / "private" / "secret").write_text("must stay outside")
    monkeypatch.setattr(worker.db_projects, "get_task_project", AsyncMock(return_value={
        "id": "project", "workspace_links": ["workspace"], "verification_paths": [".env", "staging"]}))
    runs.append(_completed_run())

    async def scenario():
        pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path / "runtime")
        task = asyncio.create_task(pool._execute(_item(root)))
        await runs[0].started.wait()
        checkout = Path(launches[0]["cwd"])
        try:
            for name in (".env", "workspace/fixture.json", "staging/settings.json"):
                copied = checkout / name
                assert copied.read_bytes() == (root / name).read_bytes()
                assert not copied.stat().st_mode & 0o222
                assert copied.resolve().is_relative_to(checkout)
            assert not (checkout / "private").exists()
            assert not (checkout / "workspace").is_symlink()
        finally:
            runs[0].release.set()
            result = await task
        assert result["status"] == "completed"
        activities = [call.kwargs["summary"] for call in agent_db.insert_activity.await_args_list]
        assert any(all(name in entry for name in (".env", "workspace", "staging")) for entry in activities)
        assert (linked / "fixture.json").read_text() == '{"ready": true}'

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("parent_field", ["workspace_links", "verification_paths"])
def test_verification_overlapping_runtime_paths_run_private_python(tmp_path, monkeypatch, verification_runtime,
                                                                  parent_field):
    runs, launches = verification_runtime
    root = _repo(tmp_path / "repo")
    (root / ".gitignore").write_text(".venv/\n")
    environment = root / ".venv"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(environment)
    interpreter = environment / "bin" / "python"
    assert interpreter.is_symlink()
    command = ["-c", "import sys; print(sys.prefix)"]
    original = subprocess.run([str(interpreter), *command], capture_output=True, text=True, timeout=5)
    assert original.returncode == 0, original.stderr
    assert Path(original.stdout.strip()) == environment
    child_field = "verification_paths" if parent_field == "workspace_links" else "workspace_links"
    monkeypatch.setattr(worker.db_projects, "get_task_project", AsyncMock(return_value={
        "id": "project", parent_field: [".venv"], child_field: [".venv/bin/python"]}))
    runs.append(_completed_run(hold=False))
    pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path / "runtime")
    result = asyncio.run(asyncio.wait_for(pool._execute(_item(root)), 10))
    assert result["status"] == "completed", result
    checkout = Path(launches[0]["cwd"])
    copied = checkout / ".venv" / "bin" / "python"
    assert copied.is_file()
    assert not copied.samefile(interpreter)
    private = subprocess.run([str(copied), *command], cwd=checkout,
                             capture_output=True, text=True, timeout=5)
    assert private.returncode == 0, private.stderr
    assert Path(private.stdout.strip()) == checkout / ".venv"
    assert interpreter.is_symlink()


def test_verification_seed_manifest_does_not_expose_source(tmp_path):
    root = _repo(tmp_path / "repo")
    (root / "alias").symlink_to(root / "tracked")
    backup = tmp_path / "backup"
    checkout = Path(worker._verification_checkout(str(root), backup))
    for manifest in (backup / "seed").rglob("baseline.json"):
        raw = manifest.read_text()
        assert "root" not in json.loads(raw)
        assert str(root) not in raw
    assert (backup / "seed" / "files" / "alias").resolve() == checkout / "tracked"


@pytest.mark.parametrize("invalid", ["metadata", "missing", "tracked"])
def test_verification_rejects_unsafe_runtime_inputs(tmp_path, monkeypatch, verification_runtime, invalid):
    _, launches = verification_runtime
    root = _repo(tmp_path / "repo")
    (root / ".gitignore").write_text("local/\n")
    local = root / "local"
    local.mkdir()
    if invalid == "metadata":
        (local / ".git").mkdir()
    path = {"missing": "missing", "tracked": "tracked"}.get(invalid, "local")
    monkeypatch.setattr(worker.db_projects, "get_task_project", AsyncMock(return_value={
        "id": "project", "verification_paths": [path]}))
    pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path / "runtime")
    result = asyncio.run(asyncio.wait_for(pool._execute(_item(root)), 10))
    assert result["failure"] == "verification_unavailable"
    assert not launches
    assert (root / "tracked").read_text() == "committed"


@pytest.mark.parametrize("directory", [False, True])
@pytest.mark.parametrize("outside_checkout", [False, True])
def test_runtime_copies_external_files_but_skips_directory_links(tmp_path, caplog, directory, outside_checkout):
    source = _repo(tmp_path / "source")
    (source / ".gitignore").write_text("workspace/\nundeclared\n")
    workspace = source / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside" if outside_checkout else source / "undeclared"
    if directory:
        outside.mkdir()
    else:
        outside.write_text("private file copy")
        outside.chmod(0o755)
    (workspace / "link").symlink_to(outside, target_is_directory=directory)
    (workspace / "regular").write_text("copied")
    destination = Path(worker._verification_checkout(str(source), tmp_path / "backup", ["workspace"]))
    link = destination / "workspace" / "link"
    assert not link.is_symlink()
    if directory:
        assert not link.exists()
        assert "workspace/link" in caplog.text
    else:
        assert link.read_bytes() == outside.read_bytes()
        assert link.stat().st_mode & 0o777 == 0o555
        assert not link.samefile(outside)
        outside.write_text("source changed")
        assert link.read_text() == "private file copy"
        assert outside.stat().st_mode & 0o777 == 0o755
    assert (destination / "workspace" / "regular").read_text() == "copied"


def test_runtime_links_between_declared_paths_stay_private(tmp_path):
    source, destination = tmp_path / "source", tmp_path / "checkout"
    source.mkdir()
    destination.mkdir()
    workspace = tmp_path / "external-workspace"
    workspace.mkdir()
    (source / "workspace").symlink_to(workspace, target_is_directory=True)
    (source / "dependency").mkdir()
    (source / "dependency" / "value").write_text("declared")
    (workspace / "link").symlink_to(source / "dependency", target_is_directory=True)
    worker._copy_verification_runtime(source, destination, ["workspace", "dependency"])
    link = destination / "workspace" / "link"
    assert link.is_symlink()
    assert not Path(link.readlink()).is_absolute()
    assert link.resolve() == destination / "dependency"
    assert (link / "value").read_text() == "declared"


@pytest.mark.installed
@pytest.mark.parametrize("absolute", [False, True])
def test_verification_runtime_preserves_package_bin_links(tmp_path, absolute):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    source = _repo(tmp_path / "source")
    (source / ".gitignore").write_text("node_modules/\n")
    modules = source / "node_modules"
    (modules / ".bin").mkdir(parents=True)
    package = modules / "pkg"
    (package / "bin").mkdir(parents=True)
    (package / "value.js").write_text("module.exports = 'private package';\n")
    script = package / "bin" / "x.js"
    script.write_text("console.log(require('../value.js'));\n")
    (modules / ".bin" / "x").symlink_to(script if absolute else "../pkg/bin/x.js")

    def run(root):
        return subprocess.run([node, "node_modules/.bin/x"], cwd=root,
                              capture_output=True, text=True, timeout=5)

    original = run(source)
    assert original.returncode == 0, original.stderr
    checkout = Path(worker._verification_checkout(str(source), tmp_path / "backup", ["node_modules"]))
    link = checkout / "node_modules" / ".bin" / "x"
    assert link.is_symlink()
    assert not Path(link.readlink()).is_absolute()
    assert link.resolve() == checkout / "node_modules" / "pkg" / "bin" / "x.js"
    (package / "value.js").write_text("throw new Error('source must not be used');\n")
    result = run(checkout)
    assert result.returncode == 0, result.stderr
    assert result.stdout == original.stdout


@pytest.mark.parametrize("editable", ["pth", "finder", "strict-relative", "strict-absolute", "strict-aliased"])
@pytest.mark.parametrize("symlinks", [False, True])
def test_verification_virtualenv_runs_private_checkout_code(tmp_path, monkeypatch, editable, symlinks):
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    developer = _repo(tmp_path / "developer")
    (developer / ".gitignore").write_text(".venv\nbuild\n__pycache__/\n")
    package = developer / "src" / "checkout_probe"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("VALUE = 1\n")
    (developer / "test_probe.py").write_text(
        "import checkout_probe\n"
        "from pathlib import Path\n"
        "def test_value():\n"
        "    print(Path(checkout_probe.__file__).resolve())\n"
        "    assert checkout_probe.VALUE == 1\n"
    )
    _git(developer, "add", ".gitignore", "src", "test_probe.py")
    _git(developer, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", "package")
    environment = developer / ".venv" if editable == "pth" else tmp_path / "environment"
    # The venv CLI uses symlinks by default; EnvBuilder's default hides that path.
    venv.EnvBuilder(with_pip=False, symlinks=symlinks).create(environment)
    assert (environment / "bin" / "python").is_symlink() == symlinks
    if editable != "pth":
        (developer / ".venv").symlink_to(environment, target_is_directory=True)
    site = environment / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    # Copy the installed test runner only: the fixture needs neither pip nor network access.
    for name in ("pytest", "_pytest", "pluggy", "packaging", "iniconfig", "pygments", "py"):
        spec = importlib.util.find_spec(name)
        if spec.submodule_search_locations is None:
            shutil.copy2(spec.origin, site / Path(spec.origin).name)
        else:
            shutil.copytree(Path(spec.origin).parent, site / name, ignore=shutil.ignore_patterns("__pycache__"))
    if editable == "pth":
        (site / "checkout_probe.pth").write_text(str(developer / "src") + "\n")
    elif editable.startswith("strict-"):
        # setuptools strict editable installs use a .pth and an auxiliary link tree.
        linked_package = developer / "build" / "__editable__.checkout_probe" / "checkout_probe"
        linked_package.mkdir(parents=True)
        (linked_package / "__init__.py").symlink_to(
            package / "__init__.py" if editable in {"strict-absolute", "strict-aliased"} else
            "../../../src/checkout_probe/__init__.py")
        py_compile.compile(str(linked_package / "__init__.py"), doraise=True)
        (site / "checkout_probe.pth").write_text(str(linked_package.parent) + "\n")
    else:
        (site / "__editable___checkout_probe_finder.py").write_text(
            "import sys\nfrom importlib.machinery import PathFinder\n"
            f"MAPPING = {{'checkout_probe': {str(developer / 'src')!r}}}\n"
            "class Finder:\n"
            "    @classmethod\n"
            "    def find_spec(cls, fullname, path=None, target=None):\n"
            "        if fullname in MAPPING:\n"
            "            return PathFinder.find_spec(fullname, [MAPPING[fullname]])\n"
            "def install():\n    sys.meta_path.append(Finder)\n"
        )
        (site / "checkout_probe.pth").write_text("import __editable___checkout_probe_finder; __editable___checkout_probe_finder.install()\n")
    executable = environment / "bin" / "pytest"
    shebang = (f"#!{environment / 'bin' / 'python'}\n" if editable == "pth" else
               f"#!/bin/sh\n'''exec' '{environment / 'bin' / 'python'}' \"$0\" \"$@\"\n' '''\n")
    executable.write_text(shebang + "import pytest\nraise SystemExit(pytest.main())\n")
    executable.chmod(0o755)

    def run(root, command):
        return subprocess.run([str(root / ".venv" / "bin" / command[0]), *command[1:]],
                              cwd=root, capture_output=True, text=True, timeout=20)

    assert run(developer, ["pytest", "-q", "-s", "-p", "no:cacheprovider", "test_probe.py"]).returncode == 0
    if editable.startswith("strict-"):
        assert Path(importlib.util.cache_from_source(str(linked_package / "__init__.py"))).is_file()
        assert list((linked_package / "__pycache__").glob("*.pyc"))
    source = tmp_path / "task"
    _git(developer, "worktree", "add", "--detach", str(source))
    (source / ".venv").symlink_to(environment, target_is_directory=True)
    runtime_paths = [".venv"]
    if editable.startswith("strict-"):
        (source / "build").symlink_to(developer / "build", target_is_directory=True)
        runtime_paths.append("build")
    changed = source / "src" / "checkout_probe" / "__init__.py"
    changed.write_text("VALUE = 0\n")
    # Same-size edits in one timestamp tick must not reuse the developer's bytecode.
    original = (package / "__init__.py").stat()
    os.utime(changed, ns=(original.st_atime_ns, original.st_mtime_ns))
    runtime = tmp_path
    if editable == "strict-aliased":
        runtime = tmp_path / "runtime-alias"
        canonical = tmp_path / "nested" / "runtime"
        canonical.mkdir(parents=True)
        runtime.symlink_to(canonical, target_is_directory=True)
    checkout = Path(worker._verification_checkout(str(source), runtime / "backup", runtime_paths)).resolve()
    for interpreter in (environment / "bin").glob("python*"):
        copied = checkout / ".venv" / "bin" / interpreter.name
        assert copied.is_file()
        assert not copied.samefile(interpreter)
        assert copied.read_bytes() == interpreter.read_bytes()
        assert copied.stat().st_mode & 0o111 == interpreter.stat().st_mode & 0o111
    if editable.startswith("strict-"):
        assert list((developer / "build").rglob("*.pyc"))
    for runtime_path in runtime_paths:
        assert not list((checkout / runtime_path).rglob("*.pyc"))
    assert all(not path.stat().st_mode & 0o222 for path in (checkout / ".venv").rglob("*") if path.is_file())
    prefix = run(checkout, ["python", "-c", "import sys; print(sys.prefix)"])
    assert prefix.returncode == 0, prefix.stderr
    assert Path(prefix.stdout.strip()) == checkout / ".venv"
    for command in (["pytest"], ["python", "-m", "pytest"]):
        result = run(checkout, [*command, "-q", "-s", "-p", "no:cacheprovider", "test_probe.py"])
        assert str(checkout / "src" / "checkout_probe" / "__init__.py") in result.stdout, result.stdout + result.stderr
        assert result.returncode == 1, result.stdout + result.stderr
        assert "1 failed" in result.stdout
    if editable.startswith("strict-"):
        monitor = worker.VerificationWrites(checkout, ["src/checkout_probe/__init__.py"])
        monitor.start()
        try:
            result = run(checkout, ["python", "-c",
                "import checkout_probe; from pathlib import Path; "
                "p = Path(checkout_probe.__file__); original = p.read_bytes(); "
                "p.write_text('VALUE = 2\\n'); p.write_bytes(original)"])
            assert result.returncode == 0, result.stdout + result.stderr
            assert monitor.finish() == ["src/checkout_probe/__init__.py"]
        finally:
            monitor.close()
    assert (package / "__init__.py").read_text() == "VALUE = 1\n"
    assert (source / "src" / "checkout_probe" / "__init__.py").read_text() == "VALUE = 0\n"
    assert executable.read_text().startswith(shebang)


@pytest.mark.parametrize("change", ["rewrite", "replace", "submodule"])
def test_verification_detects_modify_then_restore(tmp_path, verification_runtime, change):
    runs, launches = verification_runtime
    root = _repo(tmp_path / "repo")
    if change == "submodule":
        upstream = _repo(tmp_path / "upstream")
        _git(root, "-c", "protocol.file.allow=always", "submodule", "add", str(upstream), "module")
        _git(root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-am", "module")
    runs.append(_completed_run())

    async def scenario():
        pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path / "runtime")
        task = asyncio.create_task(pool._execute(_item(root)))
        await runs[0].started.wait()
        checkout = Path(launches[0]["cwd"])
        before = worker._verification_snapshot(str(checkout))
        target = checkout / "module" / "tracked" if change == "submodule" else checkout / "tracked"
        original = target.read_bytes()
        if change == "replace":
            target.unlink()
        target.write_text("temporary verification fix")
        target.write_bytes(original)
        assert worker._verification_snapshot(str(checkout)) == before
        runs[0].release.set()
        result = await task
        assert result["failure"] == "verification_changed_code"
        assert result["verification"]["written_paths"]
        assert result["verification"]["restored"] is True
        assert (root / "tracked").read_text() == "committed"

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("interrupted", [False, True])
def test_verifier_launch_failure_drains_writes_and_closes_monitor(
        tmp_path, monkeypatch, verification_runtime, interrupted):
    runs, launches = verification_runtime
    root = _repo(tmp_path / "repo")
    monitors = []
    monitor_type = worker.VerificationWrites

    def monitor(*args):
        instance = monitor_type(*args)
        monitors.append(instance)
        return instance

    monkeypatch.setattr(worker, "VerificationWrites", monitor)

    class FailedLaunch(ScriptedRun):
        async def launch(self):
            target = Path(launches[-1]["cwd"]) / "tracked"
            original = target.read_bytes()
            target.write_text("temporary launch edit")
            target.write_bytes(original)
            self.started.set()
            if interrupted:
                await self.release.wait()
            raise RunStartError("launch failed after editing")

    runs.append(FailedLaunch([]))

    async def scenario():
        pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path / "runtime")
        task = asyncio.create_task(pool._execute(_item(root)))
        if interrupted:
            await runs[0].started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result = await task
            assert result["failure"] == "verification_changed_code"
            assert result["verification"]["written_paths"] == ["tracked"]
        assert runs[0].end_calls >= 1
        assert monitors and all(instance._closed for instance in monitors)
        assert (Path(launches[-1]["cwd"]) / "tracked").read_text() == "committed"
        assert (root / "tracked").read_text() == "committed"

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_monitor_failure_cannot_be_hidden_by_profile_fallback(tmp_path, monkeypatch, verification_runtime):
    runs, launches = verification_runtime
    root = _repo(tmp_path / "repo")
    runs.append(ScriptedRun([], launch_error=RunStartError("start failed")))

    def failed_monitor(self):
        raise OSError("notification queue overflowed")

    monkeypatch.setattr(worker.VerificationWrites, "finish", failed_monitor)
    pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path / "runtime")
    fallback = AsyncMock()
    monkeypatch.setattr(pool, "_fallback_profile", fallback)
    result = asyncio.run(asyncio.wait_for(pool._execute(_item(root)), 10))
    assert result["failure"] == "verification_unavailable"
    assert result["verification"]["monitoring_error"] is True
    assert len(launches) == 1
    fallback.assert_not_awaited()


def test_verification_records_writes_until_run_cleanup_finishes(tmp_path, verification_runtime):
    runs, launches = verification_runtime
    root = _repo(tmp_path / "repo")

    class WritesOnEnd(ScriptedRun):
        async def end(self):
            target = Path(launches[-1]["cwd"]) / "tracked"
            original = target.read_bytes()
            target.write_text("child writes while being stopped")
            target.write_bytes(original)
            await super().end()

    runs.append(WritesOnEnd(_completed_run(hold=False)._events))
    pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path / "runtime")
    result = asyncio.run(asyncio.wait_for(pool._execute(_item(root)), 10))
    assert result["failure"] == "verification_changed_code"
    assert result["verification"]["written_paths"] == ["tracked"]
    assert result["verification"]["restored"] is True


@pytest.mark.parametrize("submodule", [False, True])
def test_verification_cannot_push_to_developer_branch(tmp_path, verification_runtime, submodule):
    runs, launches = verification_runtime
    root = _repo(tmp_path / "repo")
    _git(root, "branch", "-M", "main")
    if submodule:
        upstream = _repo(tmp_path / "upstream")
        _git(root, "-c", "protocol.file.allow=always", "submodule", "add", str(upstream), "module")
        _git(root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-am", "module")
    source = root / "module" if submodule else root
    _git(source, "branch", "staging")
    before = _git(source, "rev-parse", "staging")
    runs.append(_completed_run())

    async def scenario():
        pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path / "runtime")
        task = asyncio.create_task(pool._execute(_item(root)))
        await runs[0].started.wait()
        checkout = Path(launches[0]["cwd"])
        execution = checkout / "module" if submodule else checkout
        (execution / "tracked").write_text("verifier commit")
        _git(execution, "add", "tracked")
        _git(execution, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", "verification")
        pushed = subprocess.run(["git", "-C", str(execution), "push", "origin", "HEAD:staging"],
                                capture_output=True, timeout=5)
        runs[0].release.set()
        result = await task
        assert result["failure"] == "verification_changed_code"
        assert result["verification"]["restored"] is True
        assert _git(source, "rev-parse", "staging") == before
        assert pushed.returncode != 0
        assert _git(execution, "remote") == ""
        alternates = Path(_git(execution, "rev-parse", "--path-format=absolute", "--git-path",
                               "objects/info/alternates"))
        assert not alternates.exists()

    asyncio.run(asyncio.wait_for(scenario(), 15))


def test_verification_checkout_refuses_a_source_that_borrows_objects(tmp_path):
    upstream = _repo(tmp_path / "upstream")
    root = tmp_path / "repo"
    _git(tmp_path, "clone", "--shared", str(upstream), str(root))
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        worker._verification_checkout(str(root), tmp_path / "backup")
    assert refused.value.reason == "object_alternates"
    assert not (tmp_path / "backup" / "checkout").exists()


def test_verification_checkout_keeps_uncommitted_staged_objects(tmp_path):
    root = tmp_path / "repo"
    _repo(root)
    (root / "new").write_text("staged content")
    _git(root, "add", "new")
    (root / "new").write_text("unstaged content")
    checkout = Path(worker._verification_checkout(str(root), tmp_path / "backup"))
    assert _git(checkout, "show", ":new") == "staged content"
    assert (checkout / "new").read_text() == "unstaged content"
    assert worker._verification_snapshot(str(checkout)) == worker._verification_snapshot(str(root))
    assert not Path(_git(checkout, "rev-parse", "--path-format=absolute", "--git-path",
                         "objects/info/alternates")).exists()


@pytest.mark.parametrize("restart", [False, True])
def test_verification_new_attempt_sees_current_head_and_fallback_reuses_checkout(
        tmp_path, monkeypatch, verification_runtime, restart):
    runs, launches = verification_runtime
    root = _repo(tmp_path / "repo")
    first_head = _git(root, "rev-parse", "HEAD")

    class FailedRun(ScriptedRun):
        async def wait(self):
            return 2

    runs.extend([
        ScriptedRun([{"type": "result", "subtype": "success", "is_error": False,
                      "result": json.dumps({"status": "failed", "summary": "Source needs a fix."})}]),
        FailedRun([], hold=True),
        _completed_run(hold=False),
    ])
    good = builtin_launch().settings
    bad = replace(good, profile=replace(good.profile, id="unavailable", fallback_profile_id=good.profile.id))
    monkeypatch.setattr(worker, "fallback_settings", AsyncMock(return_value=good))
    monkeypatch.setattr(ADAPTERS["claude-code"], "first_event_known", True, raising=False)

    async def scenario():
        runtime = tmp_path / "runtime"
        bus = MessageBus(runtime_root=runtime)
        results = []
        bus.subscribe_topic(MessageType.WORK_RESULT, results.append)
        pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=runtime)
        await pool.start(bus)
        try:
            item = _item(root, "attempt-1")
            item = replace(item, payload={**item.payload, "task_id": "s1"})
            await pool._dispatch(item)
            await pool._tasks["attempt-1"]
            assert results[-1].payload["status"] == "failed"
            assert results[-1].payload["verification"]["head"] == first_head
            assert "failure" not in results[-1].payload
            (root / "tracked").write_text("fixed")
            _git(root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-am", "fix")
            fixed = worker._verification_snapshot(str(root))
            assert fixed["head"] != first_head
            if restart:
                await pool.stop()
                pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=runtime)
                await pool.start(bus)
            monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=bad))
            retry = replace(item, target=worker_address("attempt-2"))
            await pool._dispatch(retry)
            await runs[1].started.wait()
            checkout = Path(launches[1]["cwd"])
            assert worker._verification_snapshot(str(checkout)) == fixed
            assert (checkout / "tracked").read_text() == "fixed"
            backup = pool._verification_backup("t1", "s1", str(checkout))
            assert json.loads((backup / "baseline.json").read_text())["snapshot"] == fixed
            # A later source commit must not change the checkout within this attempt.
            (root / "tracked").write_text("next change")
            _git(root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-am", "next")
            runs[1].release.set()
            await pool._tasks["attempt-2"]
            assert len(results) == 2 and len(launches) == 3
            assert launches[2]["cwd"] == str(checkout)
            assert worker._verification_snapshot(str(checkout)) == fixed
            assert results[-1].payload["status"] == "completed"
            assert results[-1].payload["verification"]["head"] == fixed["head"]
            assert results[-1].payload["verification"]["head_after"] == fixed["head"]
            assert len(results[-1].payload["fallback"]) == 1
        finally:
            await pool.stop()
            await bus.shutdown()

    asyncio.run(asyncio.wait_for(scenario(), 15))


@pytest.mark.parametrize("link", ["absolute", "relative", "chain", "directory", "submodule"])
def test_verification_symlink_writes_stay_in_checkout(tmp_path, verification_runtime, link):
    runs, launches = verification_runtime
    root = _repo(tmp_path / "repo")
    if link == "submodule":
        upstream = _repo(tmp_path / "upstream")
        _git(root, "-c", "protocol.file.allow=always", "submodule", "add", str(upstream), "module")
        _git(root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-am", "module")
        source = root / "module"
    else:
        source = root
    if link == "directory":
        (source / "folder").mkdir()
        (source / "folder" / "file").write_text("committed")
        (source / "alias").symlink_to(source / "folder", target_is_directory=True)
        write_path = "alias/file"
    else:
        (source / "alias").symlink_to("tracked" if link == "relative" else source / "tracked")
        if link == "chain":
            (source / "indirect").symlink_to("alias")
        write_path = "indirect" if link == "chain" else "alias"
    before = worker._verification_snapshot(str(root))
    runs.extend([_completed_run(), _completed_run(hold=False)])

    async def scenario():
        pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path / "runtime")
        task = asyncio.create_task(pool._execute(_item(root)))
        await runs[0].started.wait()
        checkout = Path(launches[0]["cwd"])
        execution = checkout / "module" if link == "submodule" else checkout
        (execution / write_path).write_text("silently rewritten by verifier")
        runs[0].release.set()
        result = await task
        assert result["status"] == "failed"
        assert result["failure"] == "verification_changed_code"
        assert result["verification"]["restored"] is True
        assert worker._verification_snapshot(str(root)) == before
        assert (execution / write_path).read_text() == "committed"
        assert (execution / write_path).resolve().is_relative_to(checkout)
        retry = await pool._execute(_item(root))
        assert retry["status"] == "completed"
        assert len(launches) == 2
        assert worker._verification_snapshot(str(root)) == before

    asyncio.run(asyncio.wait_for(scenario(), 15))


@pytest.mark.parametrize("link", ["absolute", "relative", "chain", "dangling"])
def test_verification_rejects_external_symlinks(tmp_path, verification_runtime, link):
    _, launches = verification_runtime
    root = _repo(tmp_path / "repo")
    outside = tmp_path / "outside"
    if link != "dangling":
        outside.write_text("must not change")
    (root / "alias").symlink_to("../outside" if link == "relative" else outside)
    if link == "chain":
        (root / "indirect").symlink_to("alias")
    before = worker._verification_snapshot(str(root))
    pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path / "runtime")
    result = asyncio.run(asyncio.wait_for(pool._execute(_item(root)), 10))
    assert result["status"] == "failed"
    assert result["failure"] == "verification_unavailable"
    assert not launches
    assert worker._verification_snapshot(str(root)) == before
    assert outside.exists() == (link != "dangling")
    if outside.exists():
        assert outside.read_text() == "must not change"


@pytest.mark.parametrize("replacement", ["file", "directory", "git_deleted"])
@pytest.mark.parametrize("retry_step", ["v1", "v2"])
@pytest.mark.parametrize("legacy_marker", [False, True])
def test_unrestorable_private_checkout_is_reseeded(tmp_path, monkeypatch, verification_runtime,
                                                  replacement, retry_step, legacy_marker):
    runs, launches = verification_runtime
    root = _repo(tmp_path / "repo")
    (root / "folder").mkdir()
    (root / "folder" / "nested").write_text("original")
    _git(root, "add", "folder")
    _git(root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", "folder")
    (root / ".gitignore").write_text("/folder\ntracked/ignored/\n")
    (root / "tracked").write_text("staged work")
    _git(root, "add", "tracked")
    (root / "tracked").write_text("unstaged work")
    (root / "untracked").write_text("developer work")
    before = worker._verification_snapshot(str(root))
    runs.extend([_completed_run(), _completed_run(hold=False)])
    runtime = tmp_path / "runtime"

    async def scenario():
        pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=runtime)
        if legacy_marker:
            # Simulate an older pool that leaves the damaged checkout and marker on disk.
            monkeypatch.setattr(pool, "_discard_verification_checkout", lambda *_: False)
        task = asyncio.create_task(pool._execute(_item(root)))
        await runs[0].started.wait()
        checkout = Path(launches[0]["cwd"])
        baseline = pool._verification_backup("t1", "v1", str(checkout))
        if replacement == "file":
            shutil.rmtree(checkout / "folder")
            (checkout / "folder").write_text("replaced directory")
        elif replacement == "directory":
            (checkout / "tracked").unlink()
            (checkout / "tracked" / "ignored").mkdir(parents=True)
            # git ls-files does not enumerate ignored files; rmdir cannot remove this tree.
            (checkout / "tracked" / "ignored" / "file").write_text("verifier output")
        else:
            shutil.rmtree(checkout / ".git")
        runs[0].release.set()
        result = await task
        assert result["failure"] == "verification_changed_code"
        assert result["verification"]["restored"] is False
        marker = pool._verification_pending("t1", str(root)) / f"{baseline.name}.json"
        assert marker.exists() is legacy_marker
        assert checkout.exists() is legacy_marker
        assert baseline.exists() is legacy_marker
        assert worker._verification_snapshot(str(root)) == before
        (root / "tracked").write_text("reviewed repair")
        before_retry = worker._verification_snapshot(str(root))
        pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=runtime)
        retry = await pool._execute(_item(root, retry_step))
        assert retry["status"] == "completed", retry
        assert len(launches) == 2
        assert not marker.exists()
        if retry_step != "v1":
            assert not baseline.exists()
        fresh = Path(launches[-1]["cwd"])
        assert worker._verification_snapshot(str(fresh)) == before_retry
        assert worker._verification_snapshot(str(root)) == before_retry
        assert (fresh / "tracked").read_text() == "reviewed repair"
        assert (fresh / "folder" / "nested").read_text() == "original"
        assert (fresh / "untracked").read_text() == "developer work"

    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_verification_restore_never_falls_back_to_enclosing_repository(tmp_path):
    root = _repo(tmp_path / "repo")
    (root / ".gitignore").write_text("private/\n")
    private = _repo(root / "private")
    backup = tmp_path / "backup"
    worker._verification_baseline(str(private), backup)
    (root / "developer-new").write_text("must survive rollback")
    before = worker._verification_snapshot(str(root))
    shutil.rmtree(private / ".git")
    assert worker._restore_verification(str(private), backup) is False
    assert worker._verification_snapshot(str(root)) == before
    assert (root / "developer-new").read_text() == "must survive rollback"


@pytest.mark.parametrize("verifier_edits", [False, True])
def test_parallel_developer_writes_survive_verification(tmp_path, verification_runtime, verifier_edits):
    runs, launches = verification_runtime
    root = _repo(tmp_path / "repo")
    runs.extend([_completed_run(), _completed_run()])

    async def scenario():
        bus = MessageBus(runtime_root=tmp_path / "runtime")
        results = []
        bus.subscribe_topic(MessageType.WORK_RESULT, results.append)
        pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path / "runtime")
        await pool.start(bus)
        try:
            await pool._dispatch(_item(root))
            verify_task = pool._tasks["v1"]
            await runs[0].started.wait()
            await pool._dispatch(_item(root, "dev", verification=False))
            dev_task = pool._tasks["dev"]
            await runs[1].started.wait()
            (root / "tracked").write_text("developer uncommitted modification")
            (root / "developer-new").write_text("developer untracked work")
            verify_root = Path(launches[0]["cwd"])
            assert Path(launches[1]["cwd"]) == root
            if verifier_edits:
                (verify_root / "tracked").write_text("verifier formatted it")
                (verify_root / "verifier-new").write_text("verifier edit")
            runs[0].release.set()
            await verify_task
            result = results[0].payload
            assert result["status"] == ("failed" if verifier_edits else "completed")
            assert (root / "tracked").read_text() == "developer uncommitted modification"
            assert (root / "developer-new").read_text() == "developer untracked work"
            assert not (root / "verifier-new").exists()
            assert (verify_root / "tracked").read_text() == "committed"
            assert not (verify_root / "verifier-new").exists()
            runs[1].release.set()
            await dev_task
            assert results[-1].payload["status"] == "completed"
        finally:
            await pool.stop()
            await bus.shutdown()

    asyncio.run(asyncio.wait_for(scenario(), 15))


@pytest.mark.parametrize("edit", [False, True])
def test_verification_checked_out_submodule(tmp_path, verification_runtime, edit):
    runs, launches = verification_runtime
    upstream = _repo(tmp_path / "upstream")
    root = _repo(tmp_path / "repo")
    _git(root, "-c", "protocol.file.allow=always", "submodule", "add", str(upstream), "module")
    _git(root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-am", "submodule")
    (root / "module" / "tracked").write_text("staged developer work")
    _git(root / "module", "add", "tracked")
    (root / "module" / "tracked").write_text("unstaged developer work")
    (root / "module" / "new").write_text("untracked developer work")
    before = worker._verification_snapshot(str(root))
    assert not before.get("error")
    runs.append(_completed_run())

    async def scenario():
        pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path / "runtime")
        task = asyncio.create_task(pool._execute(_item(root)))
        await runs[0].started.wait()
        checkout = Path(launches[0]["cwd"])
        assert worker._verification_snapshot(str(checkout)) == before
        if edit:
            (checkout / "module" / "tracked").write_text("verifier edit")
            (checkout / "module" / "new").unlink()
        runs[0].release.set()
        result = await task
        assert result["status"] == ("failed" if edit else "completed")
        if edit:
            assert result["failure"] == "verification_changed_code"
            assert result["verification"]["restored"] is True
        assert worker._verification_snapshot(str(checkout)) == before
        assert worker._verification_snapshot(str(root)) == before

    asyncio.run(asyncio.wait_for(scenario(), 15))


def test_snapshot_failure_does_not_require_code_repair(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "_verification_snapshot", lambda _: {
        "git": False, "head": None, "status_sha256": None, "error": "git_snapshot_unavailable"})
    pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path / "runtime")
    result = asyncio.run(asyncio.wait_for(pool._prepare(_item(tmp_path / "repo")), 5))
    assert result["status"] == "failed"
    assert result["failure"] == "verification_unavailable"
    assert not list(pool._verification_pending("t1", str(tmp_path / "repo")).glob("*.json"))


@pytest.mark.parametrize("stop,restore", [("timeout", True), ("kill", True), ("cancel", True),
                                         ("exception", True), ("timeout", False)])
def test_interrupted_verifier_restores_before_next_step(tmp_path, monkeypatch, verification_runtime, stop, restore):
    runs, launches = verification_runtime
    root = _repo(tmp_path / "repo")

    class BrokenRun(ScriptedRun):
        async def events(self):
            await self.release.wait()
            raise RuntimeError("event stream failed")
            yield  # async iterator

    runs.extend([BrokenRun([], hold=True) if stop == "exception" else _completed_run(),
                 _completed_run(hold=False)])
    if stop == "timeout":
        monkeypatch.setattr(worker, "_load_settings", AsyncMock(return_value=worker.WorkerSettings(0.5, 0, "verify")))

    async def scenario():
        bus = MessageBus(runtime_root=tmp_path / "runtime")
        results = []
        bus.subscribe_topic(MessageType.WORK_RESULT, results.append)
        pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path / "runtime")
        fallback = AsyncMock(return_value=builtin_launch().settings)
        monkeypatch.setattr(pool, "_fallback_profile", fallback)
        await pool.start(bus)
        try:
            await pool._dispatch(_item(root))
            task = pool._tasks["v1"]
            await runs[0].started.wait()
            checkout = Path(launches[0]["cwd"])
            (checkout / "tracked").write_text("verifier edit before interruption")
            (checkout / "new").write_text("verifier new file")
            real_restore = worker._restore_verification
            if not restore:
                monkeypatch.setattr(worker, "_restore_verification", lambda *args, **kwargs: False)
            if stop == "kill":
                assert await pool.kill("v1")
            elif stop == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                if stop == "exception":
                    runs[0].release.set()
                await task
            assert runs[0].end_calls >= 1
            fallback.assert_not_awaited()  # A profile fallback must not hide a verifier's edits.
            if restore:
                assert (checkout / "tracked").read_text() == "committed"
                assert not (checkout / "new").exists()
            else:
                assert not checkout.exists()
                assert not list(pool._verification_pending("t1", str(root)).glob("*.json"))
            assert (root / "tracked").read_text() == "committed"
            if stop in {"timeout", "exception"}:
                assert results[0].payload["failure"] == "verification_changed_code"
                assert results[0].payload["verification"]["restored"] is restore
            else:
                assert not results  # kill/cancel retain their no-result contract
            if not restore:
                await pool.stop()
                pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path / "runtime")
                await pool.start(bus)
                await pool._dispatch(_item(root, "new-verification-step"))
                await pool._tasks["new-verification-step"]
                assert results[-1].payload["failure"] == "verification_unavailable"
                assert len(launches) == 1
                assert not list(pool._verification_pending("t1", str(root)).glob("*.json"))
                monkeypatch.setattr(worker, "_restore_verification", real_restore)
            await pool._dispatch(_item(root, "new-verification-step"))
            await pool._tasks["new-verification-step"]
            assert results[-1].payload["status"] == "completed"
            assert (root / "tracked").read_text() == "committed"
            assert not (root / "new").exists()
        finally:
            await pool.stop()
            await bus.shutdown()

    asyncio.run(asyncio.wait_for(scenario(), 15))
