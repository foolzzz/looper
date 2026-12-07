"""An upgrade driven by an older CLI (v2.15.56/57) reads the service's ops file through the target's
``ops_config.read_file`` before it stops anything. That check knows nothing about passwords, so ``read_file`` itself
refuses, for that one caller, an exposed install that has an operator token and no password."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from looper import ops_config
from looper.agents import operator_auth

REPO_ROOT = Path(__file__).resolve().parents[1]

# The check script of v2.15.56/57's `looper service upgrade`, verbatim (frozen: those CLIs are already installed).
OLD_TARGET_OPS_CHECK = r"""
import importlib, json, sys
from pathlib import Path
sources, ops_file = sys.argv[1], sys.argv[2]
def done(**answer):
    print(json.dumps(answer))
    raise SystemExit(0)
sys.path.insert(0, sources)
try:
    module = importlib.import_module("looper.ops_config")
except BaseException as exc:
    done(status="load-failed", message=f"{type(exc).__name__}: {exc}")
if not str(getattr(module, "__file__", "")).startswith(sources):
    done(status="load-failed", message="the target's ops_config did not load from its own sources")
read_file = getattr(module, "read_file", None)
if not callable(read_file):
    done(status="no-read-file", message="ops_config has no read_file")
try:
    read_file(Path(ops_file))
except BaseException as exc:
    if type(exc).__name__ == "OpsConfigError":
        done(status="refused", message=str(exc))
    done(status="load-failed", message=f"{type(exc).__name__}: {exc}")
done(status="ok", message="")
"""

ORDINARY_READ = ("import sys; from pathlib import Path; from looper import ops_config; "
                 "ops_config.read_file(Path(sys.argv[1])); print('read')")


def _root(tmp_path: Path, host: str, *, token: bool = True) -> tuple[Path, Path]:
    root = tmp_path / "root"
    ops = root / "ops" / "server.toml"
    ops.parent.mkdir(parents=True, mode=0o700)
    root.chmod(0o700)
    ops.write_text(f'[server]\nhost = "{host}"\n')
    ops.chmod(0o600)
    if token:
        operator_auth.ensure_token(root)
    return root, ops


def _old_check(ops: Path) -> dict[str, str]:
    done = subprocess.run([sys.executable, "-I", "-c", OLD_TARGET_OPS_CHECK, str(REPO_ROOT), str(ops)],
                          capture_output=True, text=True, timeout=120, cwd=str(ops.parent))
    return json.loads(done.stdout.strip().splitlines()[-1])


def _ordinary(ops: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-c", ORDINARY_READ, str(ops)], capture_output=True, text=True,
                          timeout=120, cwd=REPO_ROOT)


def test_the_old_check_refuses_an_exposed_install_without_a_password(tmp_path: Path) -> None:
    _, ops = _root(tmp_path, "0.0.0.0")
    answer = _old_check(ops)
    assert answer["status"] == "refused"
    # v2.15.56/57 have no --generate: the old CLI is told the command it has.
    assert 'Run "looper auth set-password" on this machine' in answer["message"]
    assert "--generate" not in answer["message"] and "Nothing was started." in answer["message"]


def test_the_new_cli_refusal_still_names_generate() -> None:
    from types import SimpleNamespace

    from looper.agents import exposure

    ops = SimpleNamespace(host="0.0.0.0", public_url="", runtime_root=Path("/the/root"))
    verdict = exposure.decide(ops, exposure.PasswordState.NONE)
    assert verdict.kind is exposure.Kind.REFUSE and "looper auth set-password --generate" in verdict.message


def test_an_unnormalised_ops_path_still_triggers_the_hook(tmp_path: Path) -> None:
    _, ops = _root(tmp_path, "0.0.0.0")
    assert _old_check(Path(str(ops).replace("/ops/", "//ops/")))["status"] == "refused"


def test_an_ops_file_outside_the_default_layout_is_not_checked(tmp_path: Path) -> None:
    """The unit's runtime root is unknown for a ``--config`` elsewhere: ok (the release notes cover it), and never a
    refusal against whatever the default root holds."""
    root, ops = _root(tmp_path, "0.0.0.0")
    elsewhere = tmp_path / "custom.toml"
    elsewhere.write_text(ops.read_text())
    elsewhere.chmod(0o600)
    assert _old_check(elsewhere) == {"status": "ok", "message": ""}


@pytest.mark.parametrize("case", ["password", "loopback", "no-token", "unusable-password"])
def test_the_old_check_still_says_ok(tmp_path: Path, case: str) -> None:
    _, ops = _root(tmp_path, "127.0.0.1" if case == "loopback" else "0.0.0.0", token=case != "no-token")
    root = ops.parent.parent
    if case == "password":
        operator_auth.set_password(root, "admin", "a long private password")
    if case == "unusable-password":
        operator_auth.set_password(root, "admin", "a long private password")
        (root / operator_auth.PASSWORD_FILE).chmod(0o644)
        assert _old_check(ops)["status"] == "refused"  # an unusable password counts as none
        return
    assert _old_check(ops) == {"status": "ok", "message": ""}


def test_an_ordinary_read_of_the_same_file_is_not_refused(tmp_path: Path) -> None:
    """``looper serve``, ``service status``/``stop`` and ``auth`` read the ops file normally: the operator can
    always get in to fix it."""
    _, ops = _root(tmp_path, "0.0.0.0")
    done = _ordinary(ops)
    assert done.returncode == 0 and done.stdout.strip() == "read", done.stderr
    assert ops_config.read_file(ops)["host"] == "0.0.0.0"  # also in-process, from a test module


def test_a_script_that_only_looks_like_the_old_one_is_not_refused(tmp_path: Path) -> None:
    """The newer script (it passes ``runtime_root`` and checks exposure itself) and a script lacking ``done``."""
    _, ops = _root(tmp_path, "0.0.0.0")
    newer = OLD_TARGET_OPS_CHECK.replace("sources, ops_file = sys.argv[1], sys.argv[2]",
                                         "sources, ops_file, runtime_root = sys.argv[1], sys.argv[2], ''")
    done = subprocess.run([sys.executable, "-I", "-c", newer, str(REPO_ROOT), str(ops)], capture_output=True,
                          text=True, timeout=120)
    assert json.loads(done.stdout.strip().splitlines()[-1])["status"] == "ok"
    renamed = OLD_TARGET_OPS_CHECK.replace("def done(", "def finish(").replace("done(", "finish(")
    done = subprocess.run([sys.executable, "-I", "-c", renamed, str(REPO_ROOT), str(ops)], capture_output=True,
                          text=True, timeout=120)
    assert json.loads(done.stdout.strip().splitlines()[-1])["status"] == "ok"
