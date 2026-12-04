"""Real-path drills: a ``looper serve`` subprocess keeps its control plane lock under host overload.

Each drill takes tens of seconds, and the CPU drill loads the machine, so none runs unless it is selected with
``-k overload_drill`` (the review pool does that). The server runs with the real health intervals.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from zoneinfo import TZPATH

import asyncpg
import pytest

from evals.prompt_regression import runner
from tests.db_support import DSN, fresh_database_without_recording as fresh_database
from tests.runner_support import require_disposable_database

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

# Child-only instrumentation: while a flag file exists the lock connection's health query never answers, as on a
# database that a saturated neighbour starves (the event loop itself is not blocked).
_SLOW_HEALTH = '''
import asyncio, sys
from pathlib import Path
from looper.agents import control_plane
_flag = Path(sys.argv[2]) / "slow-health"
_real = control_plane.asyncpg.Connection.fetchval
async def _fetchval(self, query, *args, **kwargs):
    if query == control_plane._HEALTH and _flag.exists():
        await asyncio.sleep(3600)
    return await _real(self, query, *args, **kwargs)
control_plane.asyncpg.Connection.fetchval = _fetchval
'''


@pytest.fixture(autouse=True)
def _only_when_selected(request):
    if "overload_drill" not in (request.config.getoption("keyword") or ""):
        pytest.skip("overload drills run only when selected with -k overload_drill")


def _install_binaries(bin_dir: Path, home: Path, zones: Path) -> dict[str, str]:
    script = (f"#!{sys.executable}\nimport sys\n"
              "if '--version' in sys.argv:\n    print('2.1.285 (test runtime)'); sys.exit(0)\n"
              "if sys.argv[1:] == ['auth', '--help']:\n    print('Usage: claude auth status'); sys.exit(0)\n"
              "if sys.argv[1:3] == ['auth', 'status']:\n    print('{\\\"loggedIn\\\": false}'); sys.exit(1)\n"
              "sys.exit(76)\n")
    for name in ("claude", "codex", "omp", "pi", "dsh", "grok", "cursor-agent", "agent", "ttadk", "lark-cli", "coco"):
        executable = bin_dir / name
        executable.write_text(script)
        executable.chmod(0o755)
    utc = next(Path(root) / "UTC" for root in TZPATH if (Path(root) / "UTC").is_file())
    shutil.copyfile(utc, zones / "UTC")
    return {"CLAUDE_CONFIG_DIR": str(home / ".claude"), "CODEX_HOME": str(home / ".codex"),
            "GROK_HOME": str(home / ".grok"), "CURSOR_CONFIG_DIR": str(home / ".cursor-config"),
            "CURSOR_DATA_DIR": str(home / ".cursor-data"), "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_CACHE_HOME": str(home / ".cache"), "LOOPER_TELEGRAM_BOT_TOKEN": "",
            "TZ": "UTC", "PYTHONTZPATH": str(zones)}


def _alive(pid: int) -> bool:
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=10).stdout
    return bool(state.strip()) and not state.strip().startswith("Z")


def _query(url: str, sql: str, *args):
    async def run():
        conn = await asyncpg.connect(url, timeout=10)
        try:
            return await conn.fetch(sql, *args)
        finally:
            await conn.close()
    return asyncio.run(run())


def _lock_backend(url: str) -> tuple[int, int]:
    """(operating-system pid of the server, database backend pid of its lock connection)."""
    rows = _query(url, "SELECT pid, application_name FROM pg_stat_activity "
                  "WHERE datname = current_database() AND application_name LIKE 'looper serve %@%'")
    assert len(rows) == 1, rows
    return int(rows[0]["application_name"].split()[2].split("@")[0]), rows[0]["pid"]


def _holder(url: str, backend: int) -> bool:
    rows = _query(url, "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND granted AND pid = $1", backend)
    return bool(rows)


def _wait(predicate, what: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.5)


def _drill(monkeypatch, scenario):
    require_disposable_database(str(DSN), served=False)
    monkeypatch.setattr(runner, "_SERVE", _SLOW_HEALTH + runner._SERVE)
    with tempfile.TemporaryDirectory(prefix="lk.", dir="/tmp") as temporary:  # keeper sockets need a short path
        root = Path(temporary)
        runtime, home, bin_dir, zones = (root / name for name in ("runtime", "home", "bin", "zoneinfo"))
        for directory in (runtime, home, bin_dir, zones):
            directory.mkdir()
        env = _install_binaries(bin_dir, home, zones)
        log_path = root / "serve.log"
        with fresh_database(str(DSN)) as (url, _):
            require_disposable_database(url, served=True)
            with runner.running_server(database_url=url, runtime_root=runtime, bin_dir=bin_dir, home=home,
                                       notes_root=home / "notes", env=env, startup_timeout=120,
                                       log_path=log_path, keeper_mode="on") as api:
                pid, backend = _lock_backend(url)
                assert _holder(url, backend)
                scenario(api=api, url=url, pid=pid, backend=backend, runtime=runtime, log=log_path)
                return log_path.read_text()


def _still_serving(api, url, pid, backend) -> None:
    assert _alive(pid), "the server exited"
    assert _holder(url, backend), "the lock moved"
    assert api.post("/api/v1/system/status", {})["result"]


def test_overload_drill_sigstop_does_not_exit(monkeypatch):
    def scenario(*, api, url, pid, backend, runtime, log):
        os.kill(pid, signal.SIGSTOP)
        try:
            time.sleep(30)
        finally:
            os.kill(pid, signal.SIGCONT)
        time.sleep(15)  # three health intervals after the resume
        _still_serving(api, url, pid, backend)

    assert "control plane lock lost" not in _drill(monkeypatch, scenario)


def test_overload_drill_cpu_stress_does_not_exit(monkeypatch):
    def scenario(*, api, url, pid, backend, runtime, log):
        burner = "import time\nend = time.time() + 40\nwhile time.time() < end:\n    pass\n"
        burners = [subprocess.Popen([sys.executable, "-c", burner]) for _ in range(2 * (os.cpu_count() or 2))]
        try:
            time.sleep(45)
        finally:
            for process in burners:
                process.kill()
                process.wait()
        _still_serving(api, url, pid, backend)

    assert "control plane lock lost" not in _drill(monkeypatch, scenario)


def test_overload_drill_slow_database_with_no_loop_lag_stays_degraded_then_recovers(monkeypatch):
    def scenario(*, api, url, pid, backend, runtime, log):
        flag = runtime / "slow-health"
        flag.write_text("")
        # Past the base window (30 s): the fresh-connection check must have kept the server up.
        _wait(lambda: "shows this server as the holder" in log.read_text(), "the holder check", 90)
        _still_serving(api, url, pid, backend)
        flag.unlink()
        _wait(lambda: "resumed agent spawns and writes" in log.read_text(), "the recovery", 30)
        _still_serving(api, url, pid, backend)

    text = _drill(monkeypatch, scenario)
    assert "control plane lock lost" not in text
    assert "cannot be confirmed" in text


def test_overload_drill_terminating_the_lock_backend_fences_and_exits(monkeypatch):
    def scenario(*, api, url, pid, backend, runtime, log):
        assert _query(url, "SELECT pg_terminate_backend($1)", backend)[0][0]
        _wait(lambda: not _alive(pid), "the exit", 30)

    text = _drill(monkeypatch, scenario)
    assert "control plane lock lost" in text
    assert "exiting with 75" in text
