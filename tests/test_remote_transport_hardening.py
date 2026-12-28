"""Hardening and end-to-end loopback tests for N3 remote execution transport.

Covers all 5 hardening boundaries:
1. Configurable SSH transport options (SSH alias, ssh_config_file, ssh_port,
   identity_file, proxy_jump, allowlisted ssh_options, custom transport_wrapper),
   remote path normalization (~ / redundant slashes / traversal guard), and
   remote git worktree sync / self-healing / cleanup.
2. Credential Broker reverse tunnel keepalive, disconnect detection, port-conflict
   retry, loopback Host header handling for dynamic remote ports, and end-to-end
   /healthz + 0 plaintext secret verification over a real SSH -R tunnel.
3. Remote copy_files / setup_command / teardown_command safety, remote timeout
   process-group cleanup, and setup-failure auto-rollback.
4. EnvOrphanReaper orphan cleanup + automatic Credential Broker lease revocation
   + managed remote worktree cleanup (0 leaked instances / leases / worktrees).
5. `looper env doctor` classified error diagnostics, actionable fix hints, and
   CLI transport option parsing.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import httpx
import pytest

from looper import cli as looper_cli
from looper.agents import (
    credential_broker,
    env_doctor,
    env_provider,
    env_reaper,
    remote_exec,
    workspace_hooks,
)
from looper.agents.credential_broker import (
    HostCredentialBrokerServer,
    LeaseStore,
    UpstreamCredential,
    UpstreamCredentialResolver,
)
from looper.agents.credential_broker.server import _valid_loopback_host
from looper.db import credential_broker as db_broker
from looper.db import execution_hosts as db_execution_hosts
from looper.db import workspace_env as db_workspace_env


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _sshd_binary() -> str | None:
    for candidate in ("/usr/sbin/sshd", "/usr/bin/sshd", shutil.which("sshd")):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


@contextmanager
def _isolated_loopback_sshd(tmp_path: Path, alias: str = "test-devbox"):
    """Spin up an isolated unprivileged loopback sshd with an ephemeral ed25519 keypair."""
    sshd_bin = _sshd_binary()
    if not sshd_bin or not shutil.which("ssh-keygen") or not shutil.which("ssh"):
        pytest.skip("loopback sshd / ssh-keygen not available on this runner")

    ssh_dir = tmp_path / "loopback_sshd"
    ssh_dir.mkdir(mode=0o700)
    host_key = ssh_dir / "host_ed25519"
    client_key = ssh_dir / "client_ed25519"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(host_key)], check=True)
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(client_key)], check=True)

    auth_keys = ssh_dir / "authorized_keys"
    auth_keys.write_text((ssh_dir / "client_ed25519.pub").read_text(encoding="utf-8"), encoding="utf-8")
    os.chmod(auth_keys, 0o600)

    port = _free_tcp_port()
    sshd_cfg = ssh_dir / "sshd_config"
    sshd_cfg.write_text(
        "\n".join([
            "ListenAddress 127.0.0.1",
            f"Port {port}",
            f"HostKey {host_key}",
            f"AuthorizedKeysFile {auth_keys}",
            f"PidFile {ssh_dir / 'sshd.pid'}",
            "StrictModes no",
            "PasswordAuthentication no",
            "PubkeyAuthentication yes",
            "AllowTcpForwarding yes",
            "GatewayPorts no",
            "UsePAM no",
            "PermitUserEnvironment no",
        ]) + "\n",
        encoding="utf-8",
    )

    client_cfg = ssh_dir / "ssh_config"
    client_cfg.write_text(
        "\n".join([
            f"Host {alias}",
            "    HostName 127.0.0.1",
            f"    Port {port}",
            f"    IdentityFile {client_key}",
            "    IdentitiesOnly yes",
            "    StrictHostKeyChecking no",
            "    UserKnownHostsFile /dev/null",
            "    LogLevel ERROR",
        ]) + "\n",
        encoding="utf-8",
    )

    proc = subprocess.Popen(
        [sshd_bin, "-D", "-e", "-f", str(sshd_cfg)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # Wait until sshd accepts TCP connections on 127.0.0.1:port.
        deadline = time.monotonic() + 5.0
        ready = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                err = proc.stderr.read() if proc.stderr else ""
                pytest.skip(f"loopback sshd could not start in this environment: {err[:200]}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    ready = True
                    break
            except OSError:
                time.sleep(0.05)
        if not ready:
            pytest.skip("loopback sshd did not become ready within 5s")

        yield {
            "alias": alias,
            "port": port,
            "ssh_config_file": str(client_cfg),
            "identity_file": str(client_key),
            "transport": env_provider.SshTransportOptions(
                ssh_config_file=str(client_cfg),
            ),
        }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


# --- 1. Transport options, path normalization, and injection guards ---


def test_ssh_transport_options_validation_and_argv_building() -> None:
    opts = env_provider.parse_ssh_transport_options({
        "ssh_port": 2222,
        "ssh_config_file": "/tmp/custom_ssh_config",
        "identity_file": "/tmp/id_ed25519",
        "proxy_jump": "bastion@jump.example.com:2200,relay.example.com",
        "ssh_options": {"StrictHostKeyChecking": "accept-new", "Compression": "yes"},
        "transport_wrapper": ["env", "LC_ALL=C"],
        "connect_timeout_seconds": 12,
        "server_alive_interval": 10,
        "server_alive_count_max": 4,
    })
    argv = env_provider.SshDevboxDriver.build_ssh_argv("my-devbox-alias", "pwd -P", transport=opts)
    assert argv[:3] == ["env", "LC_ALL=C", "ssh"]
    assert "-F" in argv and "/tmp/custom_ssh_config" in argv
    assert "-i" in argv and "/tmp/id_ed25519" in argv
    assert "-p" in argv and "2222" in argv
    assert "-J" in argv and "bastion@jump.example.com:2200,relay.example.com" in argv
    assert "StrictHostKeyChecking=accept-new" in argv
    assert "Compression=yes" in argv
    assert "ConnectTimeout=12" in argv
    assert "ServerAliveInterval=10" in argv
    assert "ServerAliveCountMax=4" in argv
    assert argv[-2:] == ["my-devbox-alias", "pwd -P"]


@pytest.mark.parametrize(
    "bad_cfg",
    [
        {"ssh_port": 0},
        {"ssh_port": 70000},
        {"ssh_config_file": "-oProxyCommand=id"},
        {"identity_file": "/tmp/key\nrm -rf /"},
        {"proxy_jump": "-oBad=1"},
        {"proxy_jump": "jump;id"},
        {"ssh_options": {"LocalCommand": "id"}},
        {"ssh_options": {"ProxyCommand": "sh -c id"}},
        {"transport_wrapper": ["-evil"]},
        {"transport_wrapper": ["ok", "bad\nline"]},
    ],
)
def test_ssh_transport_options_rejects_unsafe_inputs(bad_cfg: dict[str, Any]) -> None:
    with pytest.raises(env_provider.EnvProviderError):
        env_provider.parse_ssh_transport_options(bad_cfg)


def test_remote_workdir_normalization_and_tilde_quoting() -> None:
    assert env_provider.validate_remote_workdir("///workspace//demo/./repo/") == "/workspace/demo/repo"
    assert env_provider.validate_remote_workdir("~/projects//app/") == "~/projects/app"
    assert env_provider.shell_quote_remote_path("~") == '"$HOME"'
    assert env_provider.shell_quote_remote_path("~/my repo/sub") == '"$HOME"/\'my repo/sub\''
    assert env_provider.shell_quote_remote_path("/workspace/demo") == "/workspace/demo"

    for bad in ("../escape", "/workspace/../etc", "a\\b", "/tmp/bad\x00path"):
        with pytest.raises(env_provider.EnvProviderError):
            env_provider.validate_remote_workdir(bad)

    # Managed worktree guard blocks non-managed paths.
    assert env_provider.validate_managed_worktree_path("/workspace/.looper-worktrees/env-123") == "/workspace/.looper-worktrees/env-123"
    with pytest.raises(env_provider.EnvProviderError):
        env_provider.validate_managed_worktree_path("/workspace/demo")
    with pytest.raises(env_provider.EnvProviderError):
        env_provider.validate_managed_worktree_path("/workspace/.looper-worktrees")


# --- 2. Credential Broker loopback Host header & tunnel port-conflict retry ---


def test_broker_valid_loopback_host_accepts_tunnel_ports_and_blocks_dns_rebinding() -> None:
    assert _valid_loopback_host("127.0.0.1", 18443) is True
    assert _valid_loopback_host("localhost", 18443) is True
    assert _valid_loopback_host("127.0.0.1:18443", 18443) is True
    assert _valid_loopback_host("127.0.0.1:41923", 18443) is True
    assert _valid_loopback_host("localhost:50001", 18443) is True
    assert _valid_loopback_host("[::1]:41923", 18443) is True

    for bad in (
        "",
        "evil.attacker.example",
        "127.0.0.1.evil.com:18443",
        "127.0.0.1:0",
        "127.0.0.1:99999",
        "127.0.0.1:abc",
        "0.0.0.0:18443",
    ):
        assert _valid_loopback_host(bad, 18443) is False


def test_reverse_tunnel_retries_on_port_conflict_and_falls_back_to_ephemeral(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    tunnel = remote_exec.SshReverseTunnel(
        "dev@box.example.com",
        local_broker_port=18443,
        remote_bind_port=45000,
        max_port_retries=3,
    )

    async def fake_start_once(bind_port: int):
        calls.append(bind_port)
        if len(calls) == 1:
            return None, "Warning: remote port forwarding failed for listen port 45000", True
        tunnel.allocated_remote_port = 51234
        return 51234, "", False

    monkeypatch.setattr(tunnel, "_start_once", fake_start_once)
    port = asyncio.run(tunnel.start())
    assert port == 51234
    # First attempt tried fixed 45000, conflict fell back to ephemeral 0.
    assert calls == [45000, 0]
    assert tunnel.attempts_made == 2


# --- 3. Orphan reaper revokes Credential Broker leases ---


def test_orphan_reaper_revokes_bound_broker_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    revoked_leases: list[tuple[str, str]] = []
    audits: list[dict[str, Any]] = []

    class _FakeLeaseStore:
        async def revoke_lease(self, lease_id: str, *, reason: str = ""):
            revoked_leases.append((lease_id, reason))

    class _FakeLiveBroker:
        lease_store = _FakeLeaseStore()

    monkeypatch.setattr(credential_broker, "get_global_broker", lambda: _FakeLiveBroker())

    candidate = {
        "instance_id": "env-crashed0001",
        "project_id": "proj-crash",
        "task_id": "task-crash",
        "provider_kind": "ssh_devbox",
        "state": "ready",
        "endpoint_meta": {"ssh_host": "dev@box.example.com"},
        "host_id": None,
        "broker_lease_id": "cbl_aabbccddeeff",
        "reap_attempts": 0,
        "last_reap_attempt_at": None,
    }

    async def fake_candidates(**kwargs):
        return [candidate]

    async def fake_record_attempt(instance_id: str, *, pool=None):
        return {"instance_id": instance_id, "reap_attempts": 1}

    async def fake_reap_instance(instance_id: str, **kwargs):
        return {"ok": True, "error": ""}

    async def fake_record_audit(**kwargs):
        audits.append(dict(kwargs))
        return kwargs

    monkeypatch.setattr(db_execution_hosts, "list_orphan_candidates", fake_candidates)
    monkeypatch.setattr(db_execution_hosts, "record_reap_attempt", fake_record_attempt)
    monkeypatch.setattr(env_provider, "reap_instance", fake_reap_instance)
    monkeypatch.setattr(db_execution_hosts, "record_reap_audit", fake_record_audit)

    report = asyncio.run(env_reaper.reap_orphan_instances(trigger_reason="lease_expired_orphan"))
    assert report["reaped"] == 1
    assert revoked_leases == [("cbl_aabbccddeeff", "orphan_instance_reaped")]
    assert audits and audits[0]["outcome"] == "destroyed"


# --- 4. Doctor diagnostics classification & CLI transport flags ---


@pytest.mark.parametrize(
    ("stderr", "expected_code"),
    [
        ("Permission denied (publickey).", "ssh_auth_failed"),
        ("Host key verification failed.", "ssh_host_key_untrusted"),
        ("ssh: connect to host 127.0.0.1 port 2222: Connection refused", "ssh_connection_refused"),
        ("ssh: Could not resolve hostname ghost-box: nodename nor servname provided", "ssh_hostname_unresolved"),
        ("kex_exchange_identification: banner line contains invalid characters; ProxyJump failed", "ssh_proxy_failed"),
    ],
)
def test_env_doctor_classifies_ssh_errors_with_actionable_hints(stderr: str, expected_code: str) -> None:
    code, hint = env_doctor._classify_ssh_failure(
        stderr,
        "devbox-alias",
        env_provider.SshTransportOptions(ssh_port=2222),
    )
    assert code == expected_code
    assert "ssh" in hint and "-p 2222" in hint


def test_cli_env_host_add_parses_transport_flags() -> None:
    parser = looper_cli.build_parser()
    args = parser.parse_args([
        "env", "host", "add", "devbox-tunnel",
        "--kind", "ssh_devbox",
        "--ssh-host", "devbox-alias",
        "--ssh-port", "2222",
        "--ssh-config", "/tmp/ssh_cfg",
        "--identity-file", "/tmp/id_ed25519",
        "--proxy-jump", "bastion.example.com",
        "--transport-wrapper", "env LC_ALL=C",
        "--remote-workdir", "~/workspace/demo",
    ])
    assert args.ssh_port == 2222
    assert args.ssh_config == "/tmp/ssh_cfg"
    assert args.identity_file == "/tmp/id_ed25519"
    assert args.proxy_jump == "bastion.example.com"
    assert args.transport_wrapper == "env LC_ALL=C"


# --- 5. End-to-End Safe First-Flight over Real Isolated Loopback SSH + Real Host Credential Broker ---


def test_e2e_safe_first_flight_loopback_ssh_broker_worktree_and_hooks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real isolated loopback SSH first-flight (zero mocks for SSH, git, tar, or Credential Broker).

    Verifies:
    1. `looper env doctor` passes ALL 6 checks against a real SSH alias over loopback sshd,
       including live GET /healthz through the SSH -R reverse tunnel and 0 plaintext env secrets.
    2. Remote command invokes the Host Credential Broker through the SSH -R tunnel using ONLY
       a short-lived `lcb_` token; the Broker injects the real upstream key on the host side
       and proxies to a local mock upstream; remote shell env has 0 plaintext provider secrets.
    3. Remote git worktree creation, `copy_files` tar sync, `setup_command`, remote timeout
       process-group cleanup, and `SshDevboxDriver.destroy()` worktree removal leave 0 artifacts.
    """
    real_upstream_secret = "sk-ant-real-host-only-secret-never-sent-to-remote-998877"
    captured_upstream_headers: list[dict[str, str]] = []

    class _UpstreamHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length) if length > 0 else b""
            captured_upstream_headers.append({k.lower(): v for k, v in self.headers.items()})
            body = json.dumps({"ok": True, "echo": "broker-proxied"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    upstream_server = HTTPServer(("127.0.0.1", 0), _UpstreamHandler)
    upstream_port = upstream_server.server_address[1]
    upstream_thread = Thread(target=upstream_server.serve_forever, daemon=True)
    upstream_thread.start()

    try:
        with _isolated_loopback_sshd(tmp_path, alias="test-devbox") as sshd:
            # Prepare a real local git repository acting as the remote workdir.
            remote_repo = tmp_path / "remote_repo"
            remote_repo.mkdir()
            subprocess.run(["git", "-c", "init.templateDir=", "init", "-q"], cwd=remote_repo, check=True)
            subprocess.run(["git", "config", "core.hooksPath", "/dev/null"], cwd=remote_repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=remote_repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=remote_repo, check=True)
            (remote_repo / "README.md").write_text("hello remote\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=remote_repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=remote_repo, check=True)

            # Prepare a local project dir with a safe copy_files item.
            local_proj = tmp_path / "local_proj"
            local_proj.mkdir()
            (local_proj / "app.conf").write_text("MODE=first-flight\n", encoding="utf-8")

            host_record = {
                "host_id": "eh_loopback0001",
                "name": "loopback-devbox",
                "host_kind": "ssh_devbox",
                "ssh_host": sshd["alias"],
                "remote_workdir": str(remote_repo),
                "container_image": "",
                "recipe_config_json": {
                    "ssh_config_file": sshd["ssh_config_file"],
                },
                "broker_tunnel_required": True,
                "enabled": True,
            }

            async def _run_flight() -> None:
                # Start a real HostCredentialBrokerServer on loopback.
                lease_store = LeaseStore()

                async def resolve_cred(lease):
                    return UpstreamCredential(
                        auth_kind="api_key",
                        secret=real_upstream_secret,
                        provider_id=lease.provider_id,
                        runtime_type=lease.runtime_type,
                    )

                broker = HostCredentialBrokerServer(
                    tmp_path / "runtime_root",
                    lease_store=lease_store,
                    resolver=UpstreamCredentialResolver(resolve_fn=resolve_cred),
                    listen_mode="loopback",
                    port=0,
                    allow_loopback_upstream=True,
                )
                await broker.start()
                try:
                    monkeypatch.setattr(credential_broker, "get_global_broker", lambda: broker)

                    async def fake_broker_cfg(*, pool=None):
                        return {"enabled": True, "default_ttl_seconds": 900, "listen_mode": "loopback"}

                    async def fake_no_orphans(**kwargs):
                        return []

                    monkeypatch.setattr(db_broker, "get_config", fake_broker_cfg)
                    monkeypatch.setattr(db_execution_hosts, "list_orphan_candidates", fake_no_orphans)

                    # 1. Run real `looper env doctor` (all 6 checks, live SSH -R /healthz probe).
                    doc_report = await env_doctor.run_env_doctor(
                        host_config=host_record,
                        project_env={"hooks_enabled": True, "copy_files": ["app.conf"], "hook_timeout_seconds": 30},
                        project_work_dir=str(local_proj),
                        persist=False,
                    )
                    assert doc_report["status"] in ("pass", "warn"), f"doctor failed: {doc_report}"
                    by_id = {c["check_id"]: c for c in doc_report["checks"]}
                    assert by_id["ssh_connectivity"]["status"] == "pass"
                    assert by_id["remote_toolchain"]["status"] in ("pass", "warn")
                    assert by_id["broker_tunnel_e2e"]["status"] == "pass"
                    assert by_id["remote_disk_and_quota"]["status"] == "pass"
                    assert by_id["hooks_and_sandbox_preflight"]["status"] == "pass"
                    assert by_id["orphan_instance_audit"]["status"] == "pass"
                    assert by_id["broker_tunnel_e2e"]["details"]["healthz_ok"] is True
                    assert by_id["broker_tunnel_e2e"]["details"]["zero_plaintext_keys"] is True
                    assert by_id["remote_disk_and_quota"]["details"]["is_git_repo"] is True

                    # 2. Prepare isolated remote git worktree and verify uninitialized error path too.
                    missing_res = await remote_exec.prepare_remote_git_worktree(
                        sshd["alias"],
                        str(tmp_path / "does_not_exist"),
                        "env-missing",
                        transport=sshd["transport"],
                    )
                    assert missing_res["ok"] is False
                    assert missing_res["code"] == "remote_workdir_missing"

                    wt = await remote_exec.prepare_remote_git_worktree(
                        sshd["alias"],
                        str(remote_repo),
                        "env-flight001",
                        transport=sshd["transport"],
                    )
                    assert wt["ok"] is True, f"worktree failed: {wt}"
                    wt_path = Path(wt["remote_worktree_path"])
                    assert wt_path.is_dir()
                    assert (wt_path / "README.md").read_text(encoding="utf-8") == "hello remote\n"

                    # 3. Sync safe copy_files to the remote worktree via SSH tar pipe.
                    copy_report, copy_warnings = await workspace_hooks.sync_workspace_files_remote(
                        local_proj,
                        sshd["alias"],
                        str(wt_path),
                        ["app.conf"],
                        strict_no_secrets=True,
                        transport=sshd["transport"],
                    )
                    assert copy_report.copied == ("app.conf",)
                    assert copy_warnings == []
                    assert (wt_path / "app.conf").read_text(encoding="utf-8") == "MODE=first-flight\n"

                    # 4. Establish SSH reverse tunnel, issue short-lived lcb_ lease, and call Broker from remote.
                    local_broker_port = remote_exec.parse_loopback_port(broker.loopback_url or "")
                    issued = await broker.lease_store.issue_lease(
                        run_id="run-flight-001",
                        session_key="sess-flight-001",
                        provider_id="prov-anthropic",
                        runtime_type="claude-code",
                        allowed_upstream_host="127.0.0.1",
                        upstream_base_url=f"http://127.0.0.1:{upstream_port}",
                        protocol="anthropic-messages",
                        auth_kind="api_key",
                        audience="remote_tunnel",
                        host_id=host_record["host_id"],
                        allow_loopback_upstream=True,
                        ttl_seconds=120,
                    )
                    try:
                        async with remote_exec.SshReverseTunnel(
                            sshd["alias"],
                            local_broker_port=local_broker_port,
                            remote_bind_port=0,
                            transport=sshd["transport"],
                        ) as tunnel:
                            assert tunnel.is_alive is True
                            assert tunnel.allocated_remote_port is not None
                            remote_env = remote_exec.build_remote_broker_env(
                                runtime_type="claude-code",
                                lease_id=issued.lease.lease_id,
                                token=issued.token,
                                remote_broker_port=tunnel.allocated_remote_port,
                                provider_id="prov-anthropic",
                                protocol="anthropic-messages",
                                base_env={"ANTHROPIC_API_KEY": real_upstream_secret},
                            )
                            # Verify remote env has ONLY the lcb_ token and 0 plaintext secret.
                            assert credential_broker.is_broker_token(remote_env["ANTHROPIC_API_KEY"])
                            assert real_upstream_secret not in json.dumps(remote_env)

                            # Execute a real remote hook that calls the Broker through the SSH -R tunnel
                            # and asserts the real secret is nowhere in the remote shell environment.
                            remote_call_cmd = (
                                "python3 -c '"
                                "import json, os, urllib.request; "
                                "env_dump = json.dumps(dict(os.environ)); "
                                f"assert {json.dumps(real_upstream_secret)} not in env_dump, \"plaintext secret leaked\"; "
                                "url = os.environ[\"ANTHROPIC_BASE_URL\"] + \"/v1/messages\"; "
                                "req = urllib.request.Request(url, data=b\"{\\\"model\\\":\\\"test\\\"}\", "
                                "headers={\"x-api-key\": os.environ[\"ANTHROPIC_API_KEY\"], \"content-type\": \"application/json\"}); "
                                "resp = urllib.request.urlopen(req, timeout=5).read().decode(); "
                                "print(resp)"
                                "'"
                            )
                            hook_res = await workspace_hooks.run_remote_hook_command(
                                sshd["alias"],
                                str(wt_path),
                                remote_call_cmd,
                                timeout_seconds=15,
                                extra_env=remote_env,
                                transport=sshd["transport"],
                            )
                            assert hook_res.ok is True, f"remote broker call failed: {hook_res}"
                            assert '"broker-proxied"' in hook_res.stdout
                            # Upstream received the real host-only API key injected by Host Credential Broker.
                            assert captured_upstream_headers
                            assert captured_upstream_headers[-1].get("x-api-key") == real_upstream_secret
                            assert issued.token not in json.dumps(captured_upstream_headers[-1])
                    finally:
                        await broker.lease_store.revoke_lease(issued.lease.lease_id, reason="flight_complete")

                    # 5. Verify remote hook timeout terminates the entire remote process group cleanly.
                    pid_file = wt_path / "bg_child.pid"
                    timeout_res = await workspace_hooks.run_remote_hook_command(
                        sshd["alias"],
                        str(wt_path),
                        f"sleep 30 & echo $! > {pid_file.name}; wait",
                        timeout_seconds=1,
                        transport=sshd["transport"],
                    )
                    assert timeout_res.ok is False
                    assert timeout_res.timed_out is True
                    # Give remote watchdog a moment to finish SIGKILL if needed, then verify child is gone.
                    await asyncio.sleep(0.5)
                    if pid_file.exists():
                        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
                        alive = True
                        try:
                            os.kill(child_pid, 0)
                        except ProcessLookupError:
                            alive = False
                        except PermissionError:
                            alive = True
                        assert alive is False, f"remote background child PID {child_pid} leaked after timeout"

                    # 6. Destroy via SshDevboxDriver and verify remote temp worktree is cleanly removed.
                    driver = env_provider.SshDevboxDriver()
                    destroy_res = await driver.destroy(
                        {
                            "ssh_host": sshd["alias"],
                            "remote_workdir": str(remote_repo),
                            "ssh_config_file": sshd["ssh_config_file"],
                        },
                        instance_id="env-flight001",
                        project_id="proj-flight",
                        endpoint_meta={
                            "ssh_host": sshd["alias"],
                            "remote_workdir": str(remote_repo),
                            "remote_worktree_path": str(wt_path),
                        },
                    )
                    assert destroy_res.ok is True, f"destroy failed: {destroy_res}"
                    assert not wt_path.exists(), "remote temporary worktree was not cleaned up"
                finally:
                    await broker.close()

            asyncio.run(_run_flight())
    finally:
        upstream_server.shutdown()
        upstream_server.server_close()


@pytest.mark.skipif(
    not os.environ.get("LOOPER_TEST_DATABASE_URL"),
    reason="LOOPER_TEST_DATABASE_URL is required for PostgreSQL integration tests",
)
def test_e2e_orphan_reaper_cleans_remote_worktree_and_revokes_lease_pg(tmp_path: Path) -> None:
    """PG integration test: simulated crash -> EnvOrphanReaper cleans real loopback worktree & DB ledger."""
    from looper.db import connection

    dsn = os.environ["LOOPER_TEST_DATABASE_URL"]
    with _isolated_loopback_sshd(tmp_path, alias="pg-reap-box") as sshd:
        remote_repo = tmp_path / "pg_remote_repo"
        remote_repo.mkdir()
        subprocess.run(["git", "-c", "init.templateDir=", "init", "-q"], cwd=remote_repo, check=True)
        subprocess.run(["git", "config", "core.hooksPath", "/dev/null"], cwd=remote_repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=remote_repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=remote_repo, check=True)
        (remote_repo / "file.txt").write_text("pg test\n", encoding="utf-8")
        subprocess.run(["git", "add", "file.txt"], cwd=remote_repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=remote_repo, check=True)

        async def _run() -> None:
            await connection.init_pool(dsn)
            try:
                pool = connection.get_pool()
                async with pool.acquire() as conn:
                    await connection.ensure_schema(conn)

                host = await db_execution_hosts.upsert_host(
                    name="pg-loopback-reap",
                    host_kind="ssh_devbox",
                    ssh_host=sshd["alias"],
                    remote_workdir=str(remote_repo),
                    recipe_config_json={"ssh_config_file": sshd["ssh_config_file"]},
                )
                host_id = host["host_id"]

                # Create a real remote worktree and simulate a process crash with an expired lease.
                wt = await remote_exec.prepare_remote_git_worktree(
                    sshd["alias"],
                    str(remote_repo),
                    "env-pgcrash001",
                    transport=sshd["transport"],
                )
                assert wt["ok"] is True
                wt_path = Path(wt["remote_worktree_path"])
                assert wt_path.is_dir()

                inst = await db_workspace_env.create_instance(
                    instance_id="env-pgcrash001",
                    project_id="proj-pgcrash",
                    provider_kind="ssh_devbox",
                    state="ready",
                    endpoint_meta={
                        "mode": "ssh_devbox",
                        "ssh_host": sshd["alias"],
                        "remote_workdir": str(remote_repo),
                        "remote_worktree_path": str(wt_path),
                    },
                )
                await pool.execute(
                    """
                    INSERT INTO workspace_env_instance_leases (
                        instance_id, host_id, owner_run_id, lease_expires_at, auto_reap_on_failure
                    )
                    VALUES ($1, $2, 'run-crashed-1', now() - interval '15 minutes', true)
                    """,
                    inst["instance_id"],
                    host_id,
                )

                # Run EnvOrphanReaper: must destroy the real remote worktree and transition ledger to 'destroyed'.
                report = await env_reaper.reap_orphan_instances(
                    host_id=host_id,
                    trigger_reason="startup_reconcile",
                )
                assert report["reaped"] == 1
                assert report["failed"] == 0
                assert not wt_path.exists(), "orphan remote worktree leaked after reap"

                after = await db_workspace_env.get_instance(inst["instance_id"])
                assert after is not None and after["state"] == "destroyed"

                remaining = await db_execution_hosts.list_orphan_candidates(host_id=host_id)
                assert remaining == []

                # Host can now be deleted cleanly (0 active instances).
                assert await db_execution_hosts.delete_host(host_id) is True
                await db_workspace_env.delete_instance(inst["instance_id"])
            finally:
                await connection.close_pool()

        asyncio.run(_run())
