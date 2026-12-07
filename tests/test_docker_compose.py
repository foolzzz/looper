from pathlib import Path

import pytest
import yaml

from looper import cli


@pytest.mark.parametrize("subcommand", ["install", "probe", "restart", "status", "uninstall", "upgrade"])
def test_container_refuses_service_commands_before_host_access(monkeypatch, capsys, subcommand):
    from looper.agents import service

    def unexpected(*args, **kwargs):
        pytest.fail("attempted host service discovery or ops loading")

    monkeypatch.setenv("LOOPER_CONTAINER", "1")
    monkeypatch.setattr(service.Host, "current", unexpected)
    monkeypatch.setattr(cli, "_load_ops", unexpected)

    assert cli.main(["service", subcommand]) == 1
    stderr = capsys.readouterr().err
    assert "docker compose" in stderr
    assert "docs/deploy/docker.md" in stderr


def test_compose_deployment_defaults():
    root = Path(__file__).resolve().parents[1]
    compose = yaml.safe_load((root / "compose.yaml").read_text())
    looper = compose["services"]["looper"]
    postgres = compose["services"]["postgres"]
    assert looper["ports"] == ["127.0.0.1:${LOOPER_PORT:-8767}:8767"]
    assert looper["user"] == "10001:10001"
    assert looper["stop_grace_period"] == "30s"
    name, digest = postgres["image"].split("@sha256:")
    assert name == "postgres"
    assert len(digest) == 64 and int(digest, 16) > 0
    assert "ports" not in postgres
    assert looper["environment"]["LOOPER_INSTALL_CLAUDE_CODE"] == "${LOOPER_INSTALL_CLAUDE_CODE:-1}"
    assert looper["environment"]["LOOPER_INSTALL_AGY"] == "${LOOPER_INSTALL_AGY:-1}"
    assert looper["healthcheck"]["start_period"] == "300s"
    assert looper["volumes"] == [
        "runtime:/var/lib/looper",
        "agent-clis:/var/lib/looper-agent-clis",
        "./docker/compose:/opt/looper-compose:ro",
    ]
    assert "agent-clis" in compose["volumes"]
    assert postgres["volumes"] == [
        "database:/var/lib/postgresql/data",
        "./docker/compose/init-db.sh:/docker-entrypoint-initdb.d/10-looper.sh:ro",
    ]
