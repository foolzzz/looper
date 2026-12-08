"""The shared throwaway-database tuning has one setting list and two installs.

Pool shards keep PostgreSQL's data directory on a tmpfs, so a restart initializes a new cluster and an
ALTER SYSTEM would be discarded: those jobs install an init script. The review-tests job leaves the data
directory on disk, so a restart keeps the cluster and an init script would not run: that job uses ALTER SYSTEM.
Both print the values the running server reports after the restart.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ci" / "tune_test_postgres.sh"

CONF = """\
max_locks_per_transaction = 1024
fsync = off
synchronous_commit = off
full_page_writes = off
max_wal_size = '1GB'
shared_buffers = '512MB'
max_connections = 400
autovacuum_naptime = '1s'
autovacuum_max_workers = 8
autovacuum_vacuum_cost_delay = 0
autovacuum_vacuum_threshold = 50
autovacuum_vacuum_scale_factor = 0.01
"""

INIT = '#!/bin/sh\ncat >> "$PGDATA/postgresql.conf" <<CONF\n' + CONF + "CONF\n"

ALTER = "".join(f"ALTER SYSTEM SET {line};\n" for line in CONF.splitlines())


def _run(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
    if env:
        merged.update(env)
    return subprocess.run(
        ["sh", str(SCRIPT), *args], capture_output=True, text=True, timeout=20, env=merged, check=False)


def test_render_conf_is_the_only_copy_of_the_setting_list() -> None:
    result = _run(["render-conf"])
    assert result.returncode == 0, result.stderr
    assert result.stdout == CONF
    text = SCRIPT.read_text()
    assert text.count("max_connections = 400") == 1
    assert text.count("shared_buffers = '512MB'") == 1
    for name in ("python-tests.yml", "review-tests.yml"):
        workflow = (ROOT / ".github" / "workflows" / name).read_text()
        assert "max_connections = 400" not in workflow
        assert "shared_buffers = '512MB'" not in workflow
        assert "fsync = off" not in workflow


def test_render_init_matches_the_historical_pool_script() -> None:
    result = _run(["render-init"])
    assert result.returncode == 0, result.stderr
    assert result.stdout == INIT


def test_render_alter_uses_the_same_lines() -> None:
    result = _run(["render-alter"])
    assert result.returncode == 0, result.stderr
    assert result.stdout == ALTER
    assert result.stdout.count("ALTER SYSTEM SET ") == CONF.count("\n")


def _docker(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    copied = tmp_path / "copied.sh"
    sql = tmp_path / "alter.sql"
    binary = tmp_path / "docker"
    binary.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        'if [ "$1" = cp ]; then\n'
        '  case $3 in\n'
        '    *:/docker-entrypoint-initdb.d/zz-tune.sh) ;;\n'
        '    *) echo "unexpected dest $3" >&2; exit 1 ;;\n'
        "  esac\n"
        '  cp -p "$2" "$STUB_CP_DEST"\n'
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = exec ]; then\n'
        '  if [ "$2" = -i ]; then\n'
        '    cat > "$STUB_SQL_DEST"\n'
        "    exit 0\n"
        "  fi\n"
        "  sql=\n"
        '  for arg in "$@"; do sql=$arg; done\n'
        '  case $sql in\n'
        '    "SHOW max_connections") printf "%s\\n" "$STUB_MAX_CONNECTIONS" ;;\n'
        '    "SHOW max_locks_per_transaction") printf "%s\\n" "$STUB_MAX_LOCKS" ;;\n'
        '    *) echo "unexpected sql: $sql" >&2; exit 1 ;;\n'
        "  esac\n"
        "  exit 0\n"
        "fi\n"
        'echo "unexpected docker $1" >&2\n'
        "exit 1\n"
    )
    binary.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:/usr/bin:/bin",
        "STUB_CP_DEST": str(copied),
        "STUB_SQL_DEST": str(sql),
        "STUB_MAX_CONNECTIONS": "400",
        "STUB_MAX_LOCKS": "1024",
    }
    return copied, env


def test_init_script_installs_an_executable_entrypoint_script(tmp_path: Path) -> None:
    copied, env = _docker(tmp_path)
    result = _run(["init-script", "pg-container"], env)
    assert result.returncode == 0, result.stderr
    assert copied.read_text() == INIT
    assert stat.S_IMODE(copied.stat().st_mode) & stat.S_IXUSR


def test_alter_system_sends_the_shared_statements(tmp_path: Path) -> None:
    _copied, env = _docker(tmp_path)
    result = _run(["alter-system", "pg-container"], env)
    assert result.returncode == 0, result.stderr
    assert Path(env["STUB_SQL_DEST"]).read_text() == ALTER


def test_show_line_prints_the_live_values(tmp_path: Path) -> None:
    _copied, env = _docker(tmp_path)
    result = _run(["show-line", "pg-container", "12"], env)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "db-tuning: max_connections=400 max_locks_per_transaction=1024 pytest_workers=12\n"


def test_show_line_accepts_the_minimum_when_the_tuning_applied(tmp_path: Path) -> None:
    _copied, env = _docker(tmp_path)
    result = _run(["show-line", "pg-container", "auto", "400"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == "db-tuning: max_connections=400 max_locks_per_transaction=1024 pytest_workers=auto\n"


def test_show_line_fails_when_max_connections_is_below_the_minimum(tmp_path: Path) -> None:
    _copied, env = _docker(tmp_path)
    env["STUB_MAX_CONNECTIONS"] = "100"
    result = _run(["show-line", "pg-container", "12", "400"], env)
    assert result.returncode != 0
    assert result.stdout == "db-tuning: max_connections=100 max_locks_per_transaction=1024 pytest_workers=12\n"
    assert "below 400" in result.stderr
    # Without a minimum the same reading is only reported. Hosted shards take that path.
    reported = _run(["show-line", "pg-container", "12"], env)
    assert reported.returncode == 0
    assert "max_connections=100" in reported.stdout


def test_show_line_rejects_a_non_numeric_connection_count_when_a_minimum_is_set(tmp_path: Path) -> None:
    _copied, env = _docker(tmp_path)
    env["STUB_MAX_CONNECTIONS"] = "400MB"
    result = _run(["show-line", "pg-container", "12", "400"], env)
    assert result.returncode != 0
    assert "not a whole number" in result.stderr


def test_usage_errors_exit_2() -> None:
    assert _run([]).returncode == 2
    assert _run(["init-script"]).returncode == 2
    assert _run(["show-line", "pg"]).returncode == 2
    assert _run(["nope"]).returncode == 2
