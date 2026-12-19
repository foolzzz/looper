"""Regression tests verifying backend path, backup, and Seatbelt rules for macOS Standalone layout.

In macOS Standalone mode, the user data root sits under
``~/Library/Application Support/Looper/`` (which contains spaces), with
``runtimes/``, ``pgdata/``, and ``ops.toml`` placed as siblings outside
``runtime-root/`` so Seatbelt never blocks confined processes from reading
the bundled Python interpreter.
"""

from __future__ import annotations

from pathlib import Path

from looper import ops_config
from looper.agents import process_confinement


def test_ops_config_supports_spaces_in_paths_and_loopback_pg_port(tmp_path: Path):
    app_support = tmp_path / "Application Support" / "Looper"
    runtime_root = app_support / "runtime-root"
    runtime_dir = app_support / "runtimes" / "2.15.91-pg17.12.0-deadbeef"
    pg_dump = runtime_dir / "postgres" / "bin" / "pg_dump"
    pg_dump.parent.mkdir(parents=True)
    pg_dump.write_text("#!/bin/sh\n", encoding="utf-8")
    pg_dump.chmod(0o755)
    runtime_root.mkdir(parents=True)
    app_support.chmod(0o700)

    ops_file = app_support / "ops.toml"
    ops_file.write_text(
        "[database]\n"
        'url = "postgresql://looper:secret123@127.0.0.1:54877/looper"\n'
        "[server]\n"
        'host = "127.0.0.1"\n'
        "port = 18767\n"
        "[backup]\n"
        f'pg_dump = "{pg_dump}"\n'
        "[agent_host]\n"
        'keeper = "on"\n',
        encoding="utf-8",
    )
    ops_file.chmod(0o600)

    loaded = ops_config.load(
        ops_config.Flags(config=str(ops_file), runtime_root=str(runtime_root)),
        environ={},
    )
    assert loaded.port == 18767
    assert loaded.host == "127.0.0.1"
    assert loaded.pg_dump == str(pg_dump)
    assert loaded.keeper_mode is ops_config.KeeperMode.ON
    assert loaded.runtime_root == runtime_root.resolve()


def test_seatbelt_denies_standalone_pg_port_and_allows_sibling_runtime_dir(tmp_path: Path):
    home = tmp_path / "home"
    app_support = home / "Library" / "Application Support" / "Looper"
    runtime_root = app_support / "runtime-root"
    sibling_runtime = app_support / "runtimes" / "v1"
    work_dir = tmp_path / "project"
    ops_file = app_support / "ops.toml"

    for d in (home, runtime_root, sibling_runtime, work_dir):
        d.mkdir(parents=True)
    ops_file.write_text("", encoding="utf-8")

    ports, sockets = process_confinement.parse_database_endpoints(
        "postgresql://looper:pw@127.0.0.1:54877/looper"
    )
    assert ports == (54877,)
    assert any(s.endswith(".s.PGSQL.54877") for s in sockets)

    request = process_confinement.ConfinementRequest(
        mode=process_confinement.ConfinementMode.ENFORCED,
        runtime_root=runtime_root,
        work_dir=work_dir,
        home=home,
        database_url="postgresql://looper:pw@127.0.0.1:54877/looper",
        ops_path=ops_file,
        looper_http_port=18767,
    )
    rules = process_confinement._rules(request)
    assert rules.reason is process_confinement.ConfinementReason.OK
    assert 54877 in rules.tcp_ports
    assert rules.runtime_root == str(runtime_root.resolve())
    # Sibling runtime directory must NOT be covered by runtime_root or read_denies.
    assert not str(sibling_runtime.resolve()).startswith(rules.runtime_root)
    assert not any(
        str(sibling_runtime.resolve()).startswith(denied)
        for denied in rules.read_denies
    )
    # Also verify rendered Seatbelt profile includes the standalone PG port deny.
    profile = process_confinement.render_seatbelt(rules)
    assert "54877" in profile
    assert "Application Support/Looper/runtime-root" in profile
    assert str(sibling_runtime.resolve()) not in profile
