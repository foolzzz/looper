"""pytest integration of the real-runtime-root guard.

Importing this module starts the guard for the pytest process. tests/conftest.py
imports it before anything else and re-exports its fixture and hooks; a
separate pytest process can load it with ``-p real_runtime_root_guard_plugin``
when this directory is on ``sys.path``.

A refusal fails the test it was recorded under, at that test's teardown.
Refusals recorded under another test or under no test are reported once for
the whole session, which then exits with a failure status. Under xdist each
worker hands those refusals to the controller.

When ``PYTEST_LOOPER_SESSION_REPORT`` names a file, the controller writes the
session's guard failures there as JSON when the session finishes: the refusals
charged to no test or to another test (they never reach the JUnit file), the
tests a refusal failed, and the workers that went down without handing over
their refusals. An empty list means none. The file is removed when the session
starts, so a session that ends before writing it leaves none, and the variable
is not passed on to child processes or nested sessions. The pool's rerun of
failed tests (scripts/ci/flaky_rerun.py) reads it: a rerun cannot clear these.

The session environment also puts the source tree under test on PYTHONPATH,
ahead of any earlier entries, so a Python subprocess that inherits it imports
``looper`` from that tree rather than from wherever the environment's editable
install points. Python searches the script directory (or, for ``-c`` and
``-m``, the cwd) before PYTHONPATH, so a subprocess started from inside
another checkout still imports that checkout's ``looper``. A directory whose
path contains ``os.pathsep`` cannot be a PYTHONPATH entry and is left out.
"""

from __future__ import annotations

import atexit
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

import real_runtime_root_guard as guard

GUARD_DIR = Path(__file__).resolve().parent
SOURCE_ROOT = GUARD_DIR.parents[1]
_WORKER_OUTPUT_KEY = "looper_runtime_root_unattributed"
_WORKER_FAILED_TESTS_KEY = "looper_runtime_root_failed_tests"
SESSION_REPORT_ENV = "PYTEST_LOOPER_SESSION_REPORT"
_unattributed: list[dict[str, object]] = []
_failed_tests: list[str] = []
_lost_workers: list[str] = []
_session_report: str | None = None


def session_roots() -> list[str]:
    """Return the real Looper roots this session protects.

    They are computed with the resolver of the tree under test, before any test
    can monkeypatch HOME: the default runtime root of the starting HOME and of
    the account's home directory, the retired ``~/.loopx`` and ``~/.codex/loopx`` of both, and an
    both ambient runtime-root variables.
    """

    if str(SOURCE_ROOT) not in sys.path:
        sys.path.insert(0, str(SOURCE_ROOT))
    from looper.paths import home_runtime_root

    homes = [Path.home()]
    try:
        import pwd

        homes.append(Path(pwd.getpwuid(os.getuid()).pw_dir))
    except (ImportError, KeyError):
        pass
    roots = [str(home_runtime_root(home)) for home in homes]
    roots += [root for home in homes for root in guard.legacy_home_roots(home)]
    for name in ("LOOPER_RUNTIME_ROOT", "LOOPX_RUNTIME_ROOT"):
        if value := (os.environ.get(name) or "").strip():
            roots.append(os.path.abspath(os.path.expanduser(value)))
    return roots


def _start() -> None:
    """Protect the real Looper roots for this process and its Python children.

    A nested pytest session inherits its parent's roots instead of protecting
    the temporary HOME it may run under.
    """

    global _session_report
    if report := (os.environ.pop(SESSION_REPORT_ENV, None) or "").strip():
        _session_report = os.path.abspath(report)
        Path(_session_report).unlink(missing_ok=True)
    inherited = os.environ.get(guard.PROTECTED_ROOTS_ENV)
    roots = inherited.split(os.pathsep) if inherited else session_roots()
    handle, report_path = tempfile.mkstemp(prefix="looper-runtime-root-guard-", suffix=".jsonl")
    os.close(handle)
    atexit.register(Path(report_path).unlink, missing_ok=True)
    guard.configure(roots, report_path)
    guard.install()
    try:
        from looper.child_env import allow
    except ImportError:
        pass
    else:
        allow(guard.PROTECTED_ROOTS_ENV, guard.REPORT_PATH_ENV)
    # The guard's sitecustomize first, then the tree under test ahead of any
    # editable install of another checkout.
    os.environ["PYTHONPATH"] = python_path(GUARD_DIR, SOURCE_ROOT, existing=os.environ.get("PYTHONPATH"))


def python_path(*directories: Path, existing: str | None = None) -> str:
    """Directories first, then ``existing``; a directory containing os.pathsep is left out."""

    parts = [str(directory) for directory in directories if directory and os.pathsep not in str(directory)]
    return os.pathsep.join([*parts, *([existing] if existing else [])])


_start()


@pytest.fixture(autouse=True)
def _refuse_real_looper_runtime_root(request: pytest.FixtureRequest):
    yield
    own, others = guard.take_violations(request.node.nodeid)
    _unattributed.extend(others)
    if own:
        _failed_tests.append(request.node.nodeid)
        pytest.fail(guard.describe(request.node.nodeid, own), pytrace=False)


def pytest_sessionfinish(session: pytest.Session) -> None:
    _unattributed.extend(guard.take_violations(None)[1])
    workeroutput = getattr(session.config, "workeroutput", None)
    if workeroutput is not None:
        workeroutput[_WORKER_OUTPUT_KEY] = list(_unattributed)
        workeroutput[_WORKER_FAILED_TESTS_KEY] = list(_failed_tests)
        return
    if _unattributed and session.exitstatus in (pytest.ExitCode.OK, pytest.ExitCode.NO_TESTS_COLLECTED):
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
    if _session_report:
        _write_session_report(_session_report)


def session_failures() -> list[dict[str, str]]:
    """The guard failures of this session so far, one entry each: ``kind`` and a one-line ``detail``."""

    failures = [{"kind": "refusal_not_charged_to_its_test",
                 "detail": f"{record.get('event')} {record.get('path')} "
                           f"(recorded under {guard.record_test_id(record) or 'no test'})"}
                for record in _unattributed]
    failures += [{"kind": "test_used_a_real_root", "detail": nodeid} for nodeid in _failed_tests]
    failures += [{"kind": "worker_lost", "detail": f"{worker}: its refusals were not reported"}
                 for worker in _lost_workers]
    return failures


def _write_session_report(path: str) -> None:
    """Replace ``path`` with the session's guard failures; on an OS error no file is left (read as unknown)."""

    partial = f"{path}.partial"
    try:
        Path(partial).write_text(json.dumps({"session_failures": session_failures()}, indent=1) + "\n",
                                 encoding="utf-8")
        os.replace(partial, path)
    except OSError:
        Path(partial).unlink(missing_ok=True)


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error) -> None:
    output = getattr(node, "workeroutput", None)
    if error is not None or not isinstance(output, dict) or _WORKER_OUTPUT_KEY not in output:
        # A worker that crashed or ended without its report took its refusals with it.
        _lost_workers.append(str(getattr(getattr(node, "gateway", None), "id", None) or "a worker"))
        return
    _unattributed.extend(output.get(_WORKER_OUTPUT_KEY, []))
    _failed_tests.extend(output.get(_WORKER_FAILED_TESTS_KEY, []))


def pytest_terminal_summary(terminalreporter) -> None:
    if _unattributed and not hasattr(terminalreporter.config, "workeroutput"):
        terminalreporter.section("real Looper roots", red=True, bold=True)
        terminalreporter.line(guard.describe_unattributed(_unattributed))
