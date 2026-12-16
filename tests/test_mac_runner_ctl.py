"""Unit tests for scripts/ci/mac_runner_ctl.py."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import plistlib
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ci" / "mac_runner_ctl.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("mac_runner_ctl", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ctl = _load_module()


def test_validate_repo_accepts_owner_repo_and_rejects_malformed() -> None:
    assert ctl.validate_repo("owner/repo") == "owner/repo"
    assert ctl.validate_repo("  my-org/my_repo.1  ") == "my-org/my_repo.1"
    for bad in ("", "noslash", "a/b/c", "owner/repo with space", "https://github.com/a/b"):
        with pytest.raises(ValueError, match="Invalid --repo"):
            ctl.validate_repo(bad)


def test_default_runner_name_sanitizes_and_bounds_length() -> None:
    assert ctl.default_runner_name("My_Mac.local") == "mac-looper-my-mac"
    assert ctl.default_runner_name("...!!!") == "mac-looper-host"
    long_name = ctl.default_runner_name("a" * 100)
    assert long_name.startswith("mac-looper-")
    assert len(long_name) <= 64


def test_runner_arch_mapping() -> None:
    assert ctl.runner_arch("arm64") == ("osx-arm64", "ARM64")
    assert ctl.runner_arch("aarch64") == ("osx-arm64", "ARM64")
    assert ctl.runner_arch("x86_64") == ("osx-x64", "X64")
    with pytest.raises(ValueError, match="Unsupported macOS architecture"):
        ctl.runner_arch("sparc")


def test_build_scrubbed_env_strips_secrets_and_isolates_paths(tmp_path: Path) -> None:
    cache_dir = tmp_path / "runner-cache"
    fake_uv_bin = tmp_path / "custom-uv-dir"
    fake_uv_bin.mkdir()
    fake_uv = fake_uv_bin / "uv"
    fake_uv.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_uv.chmod(0o755)

    fake_operator_home = tmp_path / "real-operator"
    dirty_env = {
        "HOME": str(fake_operator_home),
        "TMPDIR": str(tmp_path / "real-tmp"),
        "PATH": f"{fake_uv_bin}:/usr/bin:/bin",
        "SSH_AUTH_SOCK": "/tmp/ssh-agent.sock",
        "GITHUB_TOKEN": "ghp_secret",
        "GH_TOKEN": "gho_secret",
        "ANTHROPIC_API_KEY": "sk-ant-secret",
        "OPENAI_API_KEY": "sk-openai-secret",
        "GEMINI_API_KEY": "gemini-secret",
        "CLAUDE_CONFIG_DIR": str(fake_operator_home / ".claude"),
        "CODEX_HOME": str(fake_operator_home / ".codex"),
        "LOOPER_API_TOKEN": "looper-secret",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "HTTPS_PROXY": "http://user:pass@proxy.internal:8080",
        "DEVELOPER_DIR": "/Applications/Xcode.app/Contents/Developer",
    }

    scrubbed = ctl.build_scrubbed_env(cache_dir, source_env=dirty_env, user="runneruser")

    resolved_cache = cache_dir.resolve()
    assert scrubbed["HOME"] == str(resolved_cache / "sandbox-home")
    assert scrubbed["TMPDIR"] == str(resolved_cache / "tmp")
    assert scrubbed["XDG_CONFIG_HOME"] == str(resolved_cache / "sandbox-home" / ".config")
    assert scrubbed["XDG_CACHE_HOME"] == str(resolved_cache / "xdg-cache")
    assert scrubbed["UV_CACHE_DIR"] == str(resolved_cache / "uv-cache")
    assert scrubbed["UV_PYTHON_INSTALL_DIR"] == str(resolved_cache / "uv-python")
    assert scrubbed["RUNNER_TOOL_CACHE"] == str(resolved_cache / "work" / "_tool")
    assert scrubbed["AGENT_TOOLSDIRECTORY"] == str(resolved_cache / "work" / "_tool")
    assert scrubbed["LANG"] == "C.UTF-8"
    assert scrubbed["LC_ALL"] == "C.UTF-8"
    assert scrubbed["SHELL"] == "/bin/zsh"
    assert scrubbed["USER"] == "runneruser"
    assert scrubbed["LOGNAME"] == "runneruser"
    assert scrubbed["DEVELOPER_DIR"] == "/Applications/Xcode.app/Contents/Developer"

    path_parts = scrubbed["PATH"].split(":")
    for curated in ctl.CURATED_PATH_DIRS:
        assert curated in path_parts
    assert str(fake_uv_bin.resolve()) in path_parts

    for forbidden in (
        "SSH_AUTH_SOCK",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "LOOPER_API_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "HTTPS_PROXY",
    ):
        assert forbidden not in scrubbed


def test_build_launchd_plist_points_to_installed_copy_not_worktree(tmp_path: Path) -> None:
    install_dir = tmp_path / "install"
    cache_dir = tmp_path / "cache"
    plist = ctl.build_launchd_plist(
        install_dir,
        cache_dir,
        python_executable="/usr/bin/python3",
    )

    assert plist["Label"] == ctl.LAUNCHD_LABEL
    assert plist["KeepAlive"] is True
    assert plist["RunAtLoad"] is True
    assert plist["WorkingDirectory"] == str(install_dir.resolve())
    assert plist["StandardOutPath"] == str(cache_dir.resolve() / "logs" / "runner.stdout.log")
    assert plist["StandardErrorPath"] == str(cache_dir.resolve() / "logs" / "runner.stderr.log")

    prog_args = plist["ProgramArguments"]
    assert prog_args[0] == "/usr/bin/python3"
    assert prog_args[1] == str(install_dir.resolve() / "mac_runner_ctl.py")
    assert prog_args[1] != str(SCRIPT.resolve())
    assert prog_args[2:] == [
        "run-wrapped",
        "--install-dir",
        str(install_dir.resolve()),
        "--cache-dir",
        str(cache_dir.resolve()),
    ]

    plist_path = tmp_path / "Library" / "LaunchAgents" / "com.looper.github-mac-runner.plist"
    ctl.write_launchd_plist(plist_path, plist)
    loaded = plistlib.loads(plist_path.read_bytes())
    assert loaded == plist
    assert stat.S_IMODE(plist_path.stat().st_mode) == 0o600


def test_parse_release_asset_and_sha256_verification(tmp_path: Path) -> None:
    payload = b"fake-runner-tarball-bytes"
    digest = hashlib.sha256(payload).hexdigest()
    release = {
        "body": (
            f"- actions-runner-osx-arm64-2.339.0.tar.gz "
            f"<!-- BEGIN SHA osx-arm64 -->{digest}<!-- END SHA osx-arm64 -->"
        ),
        "assets": [
            {
                "name": "actions-runner-osx-x64-2.339.0.tar.gz",
                "browser_download_url": "https://example.invalid/x64.tar.gz",
            },
            {
                "name": "actions-runner-osx-arm64-2.339.0.tar.gz",
                "browser_download_url": "https://example.invalid/arm64.tar.gz",
            },
        ],
    }

    url, sha = ctl.parse_release_asset(release, "osx-arm64")
    assert url == "https://example.invalid/arm64.tar.gz"
    assert sha == digest

    tarball = tmp_path / "runner.tar.gz"
    tarball.write_bytes(payload)
    ctl.verify_sha256(tarball, digest)

    with pytest.raises(RuntimeError, match="SHA256 mismatch"):
        ctl.verify_sha256(tarball, "0" * 64)


def test_install_downloads_registers_copies_script_loads_launchd_and_sets_vars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_dir = tmp_path / "install"
    cache_dir = tmp_path / "cache"
    plist_path = tmp_path / "LaunchAgents" / "com.looper.github-mac-runner.plist"

    tar_bytes = b"mock-tarball-content"
    tar_sha = hashlib.sha256(tar_bytes).hexdigest()
    release_json = json.dumps(
        {
            "body": f"<!-- BEGIN SHA osx-arm64 -->{tar_sha}<!-- END SHA osx-arm64 -->",
            "assets": [
                {
                    "name": "actions-runner-osx-arm64-2.339.0.tar.gz",
                    "browser_download_url": "https://example.invalid/actions-runner-osx-arm64-2.339.0.tar.gz",
                }
            ],
        }
    )

    calls: list[dict[str, Any]] = []

    def fake_run(cmd, *, cwd=None, env=None, capture_output=False, text=False, check=False):
        calls.append({"cmd": list(cmd), "cwd": cwd, "env": env})
        if cmd[:3] == ["gh", "api", "repos/actions/runner/releases/latest"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=release_json, stderr="")
        if cmd[0] == "curl":
            out_path = Path(cmd[cmd.index("-o") + 1])
            out_path.write_bytes(tar_bytes)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "tar":
            target_dir = Path(cmd[cmd.index("-C") + 1])
            (target_dir / "config.sh").write_text("#!/bin/bash\n", encoding="utf-8")
            (target_dir / "run.sh").write_text("#!/bin/bash\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:4] == ["gh", "api", "-X", "POST"] and "registration-token" in cmd[4]:
            return subprocess.CompletedProcess(cmd, 0, stdout="FAKE_REG_TOKEN\n", stderr="")
        if cmd[0] == "xcode-select":
            return subprocess.CompletedProcess(cmd, 0, stdout="/Applications/Xcode.app/Contents/Developer\n", stderr="")
        if cmd[:2] == ["launchctl", "bootout"]:
            return subprocess.CompletedProcess(cmd, 5, stdout="", stderr="not loaded")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(ctl.subprocess, "run", fake_run)
    monkeypatch.setattr(ctl.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(ctl.os, "getuid", lambda: 501)
    monkeypatch.setenv("GITHUB_TOKEN", "should-not-leak")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-not-leak")

    rc = ctl.main(
        [
            "install",
            "--repo",
            "owner/looper",
            "--install-dir",
            str(install_dir),
            "--cache-dir",
            str(cache_dir),
            "--plist",
            str(plist_path),
            "--runner-name",
            "mac-looper-test",
            "--cap",
            "2",
        ]
    )
    assert rc == 0

    # Installed standalone script copy exists so deleting the worktree never breaks launchd.
    installed_ctl = install_dir / "mac_runner_ctl.py"
    assert installed_ctl.exists()
    assert stat.S_IMODE(installed_ctl.stat().st_mode) == 0o700

    # Plist points to the installed copy, not the repo worktree.
    plist_data = plistlib.loads(plist_path.read_bytes())
    assert plist_data["ProgramArguments"][1] == str(installed_ctl.resolve())

    # config.sh was called with scrubbed env and expected labels.
    config_call = next(c for c in calls if Path(c["cmd"][0]).name == "config.sh")
    assert "--labels" in config_call["cmd"]
    labels_arg = config_call["cmd"][config_call["cmd"].index("--labels") + 1]
    assert labels_arg == "self-hosted,macOS,ARM64,mac-looper"
    assert "GITHUB_TOKEN" not in config_call["env"]
    assert "ANTHROPIC_API_KEY" not in config_call["env"]
    assert config_call["env"]["HOME"] == str((cache_dir / "sandbox-home").resolve())

    # launchd bootout precedes bootstrap.
    cmd_tuples = [tuple(c["cmd"][:2]) for c in calls]
    bootout_idx = cmd_tuples.index(("launchctl", "bootout"))
    bootstrap_idx = cmd_tuples.index(("launchctl", "bootstrap"))
    assert bootout_idx < bootstrap_idx

    # Repo variables were set to cap=2 and online=1.
    var_cmds = [c["cmd"] for c in calls if c["cmd"][:3] == ["gh", "variable", "set"]]
    assert ["gh", "variable", "set", "MAC_RUNNER_CAP", "--repo", "owner/looper", "--body", "2"] in var_cmds
    assert ["gh", "variable", "set", "MAC_RUNNER_ONLINE", "--repo", "owner/looper", "--body", "1"] in var_cmds


def test_start_and_stop_toggle_variables_and_launchd_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "cache"
    plist_path = tmp_path / "com.looper.github-mac-runner.plist"
    plist_path.write_bytes(plistlib.dumps({"Label": ctl.LAUNCHD_LABEL}))

    calls: list[list[str]] = []

    def fake_run(cmd, *, cwd=None, env=None, capture_output=False, text=False, check=False):
        calls.append(list(cmd))
        if cmd[:2] == ["launchctl", "print"]:
            return subprocess.CompletedProcess(cmd, 113, stdout="", stderr="not loaded")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(ctl.subprocess, "run", fake_run)
    monkeypatch.setattr(ctl.os, "getuid", lambda: 501)

    assert ctl.main(["start", "--repo", "owner/looper", "--cache-dir", str(cache_dir), "--plist", str(plist_path)]) == 0
    bootstrap_idx = calls.index(["launchctl", "bootstrap", "gui/501", str(plist_path.resolve())])
    online_idx = calls.index(["gh", "variable", "set", "MAC_RUNNER_ONLINE", "--repo", "owner/looper", "--body", "1"])
    assert bootstrap_idx < online_idx

    calls.clear()
    assert ctl.main(["stop", "--repo", "owner/looper", "--plist", str(plist_path)]) == 0
    offline_idx = calls.index(["gh", "variable", "set", "MAC_RUNNER_ONLINE", "--repo", "owner/looper", "--body", "0"])
    bootout_idx = calls.index(["launchctl", "bootout", "gui/501", str(plist_path.resolve())])
    # Must flip MAC_RUNNER_ONLINE=0 BEFORE unloading launchd so GitHub stops routing immediately.
    assert offline_idx < bootout_idx


def test_uninstall_disables_routing_deregisters_and_deletes_plist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_dir = tmp_path / "install"
    cache_dir = tmp_path / "cache"
    install_dir.mkdir()
    (install_dir / "config.sh").write_text("#!/bin/bash\n", encoding="utf-8")
    plist_path = tmp_path / "com.looper.github-mac-runner.plist"
    plist_path.write_bytes(plistlib.dumps({"Label": ctl.LAUNCHD_LABEL}))

    calls: list[list[str]] = []

    def fake_run(cmd, *, cwd=None, env=None, capture_output=False, text=False, check=False):
        calls.append(list(cmd))
        if cmd[:4] == ["gh", "api", "-X", "POST"] and "remove-token" in cmd[4]:
            return subprocess.CompletedProcess(cmd, 0, stdout="FAKE_RM_TOKEN\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(ctl.subprocess, "run", fake_run)
    monkeypatch.setattr(ctl.os, "getuid", lambda: 501)

    rc = ctl.main(
        [
            "uninstall",
            "--repo",
            "owner/looper",
            "--install-dir",
            str(install_dir),
            "--cache-dir",
            str(cache_dir),
            "--plist",
            str(plist_path),
        ]
    )
    assert rc == 0
    assert not plist_path.exists()

    offline_idx = calls.index(["gh", "variable", "set", "MAC_RUNNER_ONLINE", "--repo", "owner/looper", "--body", "0"])
    bootout_idx = calls.index(["launchctl", "bootout", "gui/501", str(plist_path.resolve())])
    remove_idx = calls.index([str((install_dir / "config.sh").resolve()), "remove", "--token", "FAKE_RM_TOKEN"])
    assert offline_idx < bootout_idx < remove_idx


def test_run_wrapped_creates_0700_dirs_and_execves_scrubbed_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(Path.cwd())
    install_dir = tmp_path / "install"
    cache_dir = tmp_path / "cache"
    install_dir.mkdir()
    run_sh = install_dir / "run.sh"
    run_sh.write_text("#!/bin/bash\n", encoding="utf-8")

    exec_capture: dict[str, Any] = {}

    def fake_execve(path: str, argv: list[str], env: dict[str, str]) -> None:
        exec_capture["path"] = path
        exec_capture["argv"] = argv
        exec_capture["env"] = env

    seed_calls: list[Path] = []
    monkeypatch.setattr(ctl.os, "execve", fake_execve)
    monkeypatch.setattr(ctl, "detect_developer_dir", lambda: "/Applications/Xcode.app/Contents/Developer")
    monkeypatch.setattr(
        ctl,
        "seed_python_toolcache",
        lambda cdir, **kwargs: seed_calls.append(cdir) or None,
    )
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/leaked.sock")
    monkeypatch.setenv("LOOPER_API_TOKEN", "leaked-token")

    rc = ctl.main(["run-wrapped", "--install-dir", str(install_dir), "--cache-dir", str(cache_dir)])
    assert rc == 0
    assert seed_calls == [cache_dir.resolve()]
    assert exec_capture["path"] == "/bin/bash"
    assert exec_capture["argv"] == ["/bin/bash", str(run_sh.resolve())]
    assert "SSH_AUTH_SOCK" not in exec_capture["env"]
    assert "LOOPER_API_TOKEN" not in exec_capture["env"]
    assert exec_capture["env"]["HOME"] == str((cache_dir / "sandbox-home").resolve())
    assert exec_capture["env"]["TMPDIR"] == str((cache_dir / "tmp").resolve())
    assert exec_capture["env"]["RUNNER_TOOL_CACHE"] == str((cache_dir / "work" / "_tool").resolve())
    assert exec_capture["env"]["AGENT_TOOLSDIRECTORY"] == str((cache_dir / "work" / "_tool").resolve())

    for subdir in ("sandbox-home", "tmp", "work", "work/_tool", "xdg-cache", "uv-cache", "uv-python", "logs"):
        path = cache_dir / subdir
        assert path.is_dir()
        assert stat.S_IMODE(path.stat().st_mode) == 0o700


def test_config_failure_redacts_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(cmd, *, cwd=None, env=None, capture_output=False, text=False, check=False):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="registration error")

    monkeypatch.setattr(ctl.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError) as exc_info:
        ctl._run_checked(["/bin/false", "--token", "SUPER_SECRET_TOKEN"], redact_indices=(2,))
    assert "SUPER_SECRET_TOKEN" not in str(exc_info.value)
    assert "<redacted>" in str(exc_info.value)


def test_status_reports_local_and_github_state_as_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    install_dir = tmp_path / "install"
    cache_dir = tmp_path / "cache"
    install_dir.mkdir()
    (install_dir / "config.sh").write_text("#!/bin/bash\n", encoding="utf-8")
    (install_dir / ".runner").write_text(
        "\ufeff" + json.dumps({"agentName": "mac-looper-studio"}),
        encoding="utf-8",
    )
    plist_path = tmp_path / "com.looper.github-mac-runner.plist"
    plist_path.write_bytes(plistlib.dumps({"Label": ctl.LAUNCHD_LABEL}))

    def fake_run(cmd, *, cwd=None, env=None, capture_output=False, text=False, check=False):
        if cmd[:2] == ["launchctl", "print"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="state = running\n", stderr="")
        if cmd[:3] == ["gh", "variable", "list"]:
            payload = json.dumps(
                [
                    {"name": "MAC_RUNNER_ONLINE", "value": "1"},
                    {"name": "MAC_RUNNER_CAP", "value": "1"},
                ]
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=payload, stderr="")
        if cmd[:2] == ["gh", "api"] and cmd[2].endswith("/actions/runners"):
            payload = json.dumps(
                {
                    "runners": [
                        {
                            "name": "mac-looper-studio",
                            "os": "macOS",
                            "status": "online",
                            "busy": False,
                            "labels": [{"name": "self-hosted"}, {"name": "mac-looper"}],
                        },
                        {
                            "name": "phy-looper-runner-1",
                            "os": "Linux",
                            "status": "online",
                            "busy": False,
                            "labels": [{"name": "phy-looper"}],
                        },
                    ]
                }
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=payload, stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(ctl.subprocess, "run", fake_run)
    monkeypatch.setattr(ctl.os, "getuid", lambda: 501)

    rc = ctl.main(
        [
            "status",
            "--repo",
            "owner/looper",
            "--install-dir",
            str(install_dir),
            "--cache-dir",
            str(cache_dir),
            "--plist",
            str(plist_path),
            "--json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["installed"] is True
    assert out["runner_name"] == "mac-looper-studio"
    assert out["launchd_loaded"] is True
    assert out["variables"] == {"MAC_RUNNER_ONLINE": "1", "MAC_RUNNER_CAP": "1"}
    assert len(out["github_runners"]) == 1
    assert out["github_runners"][0]["status"] == "online"


def test_seed_python_toolcache_copies_standalone_python_and_is_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "cache"
    fake_py_root = tmp_path / "uv-python" / "cpython-3.11.15-macos-aarch64-none"
    (fake_py_root / "bin").mkdir(parents=True)
    fake_py_bin = fake_py_root / "bin" / "python3.11"
    fake_py_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_py_bin.chmod(0o755)
    (fake_py_root / "lib").mkdir()
    (fake_py_root / "lib" / "marker.txt").write_text("ok", encoding="utf-8")

    fake_uv_dir = tmp_path / "bin"
    fake_uv_dir.mkdir()
    fake_uv = fake_uv_dir / "uv"
    fake_uv.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_uv.chmod(0o755)

    calls: list[list[str]] = []

    def fake_run(cmd, *, cwd=None, env=None, capture_output=False, text=False, check=False):
        calls.append(list(cmd))
        if cmd[1:3] == ["python", "install"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[1:3] == ["python", "find"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{fake_py_bin}\n", stderr="")
        if len(cmd) >= 2 and cmd[1] == "-c":
            return subprocess.CompletedProcess(cmd, 0, stdout="3.11.15\n", stderr="")
        if cmd[1:4] == ["-m", "pip", "--version"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no pip")
        if cmd[1:4] == ["-m", "ensurepip", "--upgrade"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="installed pip", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(ctl.subprocess, "run", fake_run)
    env = ctl.build_scrubbed_env(cache_dir, extra_path_dirs=[str(fake_uv_dir)], user="runneruser")

    seeded = ctl.seed_python_toolcache(cache_dir, minor="3.11", scrubbed_env=env, machine="arm64")
    expected_dir = cache_dir.resolve() / "work" / "_tool" / "Python" / "3.11.15" / "arm64"
    assert seeded == expected_dir
    assert (expected_dir / "bin" / "python").is_symlink()
    assert (expected_dir / "lib" / "marker.txt").read_text(encoding="utf-8") == "ok"
    assert (expected_dir.parent / "arm64.complete").exists()
    assert any(c[1:4] == ["-m", "ensurepip", "--upgrade"] for c in calls)

    # Second call hits existing cache immediately without invoking uv again.
    calls.clear()
    second = ctl.seed_python_toolcache(cache_dir, minor="3.11", scrubbed_env=env, machine="arm64")
    assert second == expected_dir
    assert calls == []


def test_resolve_user_falls_back_when_uid_not_in_passwd_and_env_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ctl.os, "getuid", lambda: 999999)

    def _raise_key_error(_uid: int):
        raise KeyError("uid not found")

    monkeypatch.setattr(ctl.pwd, "getpwuid", _raise_key_error)
    for var in ("LOGNAME", "USER", "LNAME", "USERNAME"):
        monkeypatch.delenv(var, raising=False)

    assert ctl._resolve_user() == "uid-999999"


