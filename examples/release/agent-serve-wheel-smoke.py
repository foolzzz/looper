#!/usr/bin/env python3
"""A release wheel runs `looper serve`: it carries the schema and the dashboard.

Builds the wheel from this checkout, checks its contents (including every
dynamically discovered v1 domain module and registered OpenAPI operation),
installs it into a fresh virtualenv and resolves both files from the installed
package (not the checkout), and checks that it installs the ``looper`` command
(the retired ``loopx`` alias is gone). With LOOPER_TEST_DATABASE_URL pointing at
a disposable database it also starts the installed `looper serve` and fetches
the dashboard, the OpenAPI document, and the API.
Run `scripts/stage-dashboard.sh` first; the staged dashboard is not in Git.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
REQUIRED = (
    "looper/db/schema.sql",
    "looper/web/dashboard/index.html",
    "looper/agents/runtimes/runner/dsh_runner/src/main.ts",
    "looper/agents/runtimes/runner/dsh_runner/src/tool-deadlines.json",
)
CRITICAL_V1_DOMAINS = (
    "activity",
    "bot_mail",
    "bot_rooms",
    "dashboard",
    "execution_hosts",
    "fleet_pulse",
    "live_workers",
    "llm_traces",
    "operator_chat_streams",
    "projects",
    "provider_pool",
    "remote_worktree",
    "session_routing_ops",
    "sessions",
    "status",
    "task_create",
    "work_items",
    "worktree_diff",
)
CRITICAL_V1_OPERATIONS = (
    "system.status",
    "project_admin.list",
    "dashboard.task_board",
    "dashboard.task_workspace",
    "work_items.list",
    "live_workers.list",
    "worktree_diff.files",
    "execution_hosts.list",
)


def run(*cmd: str, cwd: Path, env: dict[str, str] | None = None) -> str:
    return subprocess.run(cmd, cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def expected_source_domains(root: Path = ROOT) -> tuple[str, ...]:
    """Return every public v1 domain module present in the source checkout."""
    domains_dir = root / "looper" / "agents" / "v1_domains"
    if not domains_dir.is_dir():
        return ()
    return tuple(
        sorted(
            path.stem
            for path in domains_dir.glob("*.py")
            if not path.stem.startswith("_")
        )
    )


def extract_openapi_operations(doc: Mapping[str, Any]) -> dict[str, tuple[str, str]]:
    """Extract {operationId: (METHOD, path)} from an OpenAPI 3.1 document."""
    assert doc.get("openapi") == "3.1.0", f"unexpected OpenAPI version: {doc.get('openapi')!r}"
    paths = doc.get("paths")
    assert isinstance(paths, Mapping) and paths, "OpenAPI document has no paths"
    ops: dict[str, tuple[str, str]] = {}
    for path, item in paths.items():
        if not isinstance(item, Mapping):
            continue
        for method, spec in item.items():
            if not isinstance(spec, Mapping) or "operationId" not in spec:
                continue
            op_id = spec["operationId"]
            assert isinstance(op_id, str) and op_id, f"invalid operationId at {method} {path}"
            ops[op_id] = (method.upper(), str(path))
    assert ops, "OpenAPI document exposed zero operations"
    return ops


def verify_wheel_domain_files(names: set[str], expected_domains: Sequence[str]) -> None:
    """Ensure every expected v1 domain module is packaged inside the wheel."""
    required = sorted(set(expected_domains) | set(CRITICAL_V1_DOMAINS))
    missing = [
        mod
        for mod in required
        if f"looper/agents/v1_domains/{mod}.py" not in names
    ]
    assert not missing, f"wheel lacks v1 domain modules: {missing}"


def verify_registered_domains_and_operations(
    installed_modules: Sequence[str],
    installed_doc: Mapping[str, Any],
    *,
    expected_domains: Sequence[str] = (),
    expected_operations: Mapping[str, tuple[str, str]] | None = None,
) -> dict[str, tuple[str, str]]:
    """Verify dynamic v1 domain registration and OpenAPI operation completeness."""
    installed_set = set(installed_modules)
    required_domains = set(expected_domains) | set(CRITICAL_V1_DOMAINS)
    missing_domains = sorted(required_domains - installed_set)
    assert not missing_domains, f"installed wheel did not register v1 domains: {missing_domains}"

    installed_ops = extract_openapi_operations(installed_doc)
    missing_critical = [op for op in CRITICAL_V1_OPERATIONS if op not in installed_ops]
    assert not missing_critical, f"installed OpenAPI missing critical operations: {missing_critical}"

    if expected_operations is not None:
        missing_ops = sorted(set(expected_operations) - set(installed_ops))
        assert not missing_ops, f"installed OpenAPI missing operations: {missing_ops[:20]}"
        drifted = {
            op_id: (expected_operations[op_id], installed_ops[op_id])
            for op_id in sorted(expected_operations)
            if installed_ops.get(op_id) != expected_operations[op_id]
        }
        assert not drifted, f"installed OpenAPI routes drifted: {drifted}"

    return installed_ops


def _source_openapi_operations(root: Path = ROOT) -> dict[str, tuple[str, str]] | None:
    if not (root / "looper" / "agents" / "api_v1.py").is_file():
        return None
    env = {**os.environ, "PYTHONPATH": str(root)}
    raw = run(
        sys.executable,
        "-c",
        "import json; from looper.agents import api_v1; print(json.dumps(api_v1.document()))",
        cwd=root,
        env=env,
    )
    return extract_openapi_operations(json.loads(raw))


def serve_check(
    venv: Path,
    work: Path,
    dsn: str,
    expected_operations: Mapping[str, tuple[str, str]] | None = None,
) -> None:
    port = free_port()
    env = {**os.environ, "LOOPER_DATABASE_URL": dsn}
    for name in ("LARK_APP_ID", "TELEGRAM_BOT_TOKEN"):
        env.pop(name, None)
    log = work / "serve.log"
    proc = subprocess.Popen(
        [str(venv / "bin" / "looper"), "serve", "--port", str(port), "--runtime-root", str(work / "rt")],
        cwd=work, env=env, stdout=log.open("wb"), stderr=subprocess.STDOUT,
    )

    def did_not_come_up(reason: str) -> SystemExit:
        tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-60:]
        return SystemExit(f"installed looper serve did not come up: {reason}\n" + "\n".join(tail))

    try:
        base = f"http://127.0.0.1:{port}"
        token_file = work / "rt" / "operator-token"
        deadline = time.monotonic() + 180
        while True:
            if proc.poll() is not None:
                raise did_not_come_up(f"it exited with code {proc.returncode}")
            if time.monotonic() > deadline:
                raise did_not_come_up("no running status within 180 s")
            try:
                # /api/ needs the operator token, which serve writes into the runtime root on its first start.
                auth = {"Authorization": f"Bearer {token_file.read_text().strip()}",
                        "Content-Type": "application/json"}
                request = urllib.request.Request(f"{base}/api/v1/system/status", headers=auth,
                                                 method="POST", data=b"{}")
                with urllib.request.urlopen(request, timeout=2) as response:
                    status = json.load(response)
                assert status["status"] == "ok" and status["result"]["status"] == "running", status
                break
            except OSError:
                time.sleep(0.5)
        try:
            urllib.request.urlopen(urllib.request.Request(f"{base}/api/v1/project_admin/list",
                                                         method="POST", data=b"{}"), timeout=5)
            raise SystemExit("installed looper serve answered /api/ without the operator token")
        except urllib.error.HTTPError as error:
            assert error.code == 401, error.code
        # A page load alone gets the login page; the operator's one-time sign-in link opens the dashboard.
        assert "<div id=\"root\">" not in urllib.request.urlopen(f"{base}/", timeout=5).read().decode()
        browser = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
        request = urllib.request.Request(f"{base}/api/sign_in_link", headers=auth, method="POST", data=b"")
        with urllib.request.urlopen(request, timeout=5) as response:
            browser.open(base + json.load(response)["path"], timeout=5).close()
        page = browser.open(f"{base}/", timeout=5).read().decode()
        assert "<div id=\"root\">" in page, page[:200]
        request = urllib.request.Request(f"{base}/api/v1/project_admin/list", headers=auth,
                                         method="POST", data=b"{}")
        with urllib.request.urlopen(request, timeout=5) as response:
            projects = json.load(response)
        assert projects["status"] == "ok" and isinstance(projects["result"]["projects"], list), projects
        if expected_operations is not None:
            openapi_req = urllib.request.Request(f"{base}/api/v1/openapi.json", headers=auth, method="GET")
            with urllib.request.urlopen(openapi_req, timeout=10) as response:
                live_openapi = json.load(response)
            live_ops = extract_openapi_operations(live_openapi)
            missing_critical = [op for op in CRITICAL_V1_OPERATIONS if op not in live_ops]
            assert not missing_critical, f"live /api/v1/openapi.json missing critical operations: {missing_critical}"
            missing_live = sorted(set(expected_operations) - set(live_ops))
            assert not missing_live, f"live /api/v1/openapi.json missing operations: {missing_live[:20]}"
            print(
                "PASS installed looper serve answers the dashboard, OpenAPI "
                f"({len(live_ops)} operations), and the API, and refuses /api/ without the token"
            )
        else:
            print("PASS installed looper serve answers the dashboard and the API, and refuses /api/ without the token")
    finally:
        proc.terminate()
        proc.wait(timeout=30)


def install_and_check(wheel: Path, work: Path) -> None:
    """Install one wheel and run the serve check against it."""
    names = set(zipfile.ZipFile(wheel).namelist())
    missing = [n for n in REQUIRED if n not in names]
    assert not missing, f"wheel lacks {missing}"
    assert any(n.startswith("looper/web/dashboard/assets/") for n in names), "wheel lacks dashboard assets"
    expected_domains = expected_source_domains(ROOT)
    verify_wheel_domain_files(names, expected_domains)
    print(f"PASS {wheel.name} carries the schema, dashboard, and {len(expected_domains)} v1 domains")

    venv = work / "venv"
    run("uv", "venv", "--python", sys.executable, str(venv), cwd=work)
    run("uv", "pip", "install", "--python", str(venv / "bin" / "python"), str(wheel), cwd=work)
    located = run(
        str(venv / "bin" / "python"), "-c",
        "from looper.agents.http_server import default_static_dir;"
        "from looper.db.connection import SCHEMA_PATH;"
        "print(default_static_dir()); print(SCHEMA_PATH)",
        cwd=work,
    ).split()
    static_dir, schema = Path(located[0]), Path(located[1])
    assert str(work) in str(static_dir) and (static_dir / "index.html").is_file(), static_dir
    assert str(work) in str(schema) and schema.is_file(), schema
    print("PASS the installed package resolves its own schema and dashboard")

    installed_meta = json.loads(
        run(
            str(venv / "bin" / "python"),
            "-c",
            "import json; from looper.agents import api_v1, v1_domains; "
            "print(json.dumps({'modules': list(v1_domains.MODULES), 'document': api_v1.document()}))",
            cwd=work,
        )
    )
    expected_ops = _source_openapi_operations(ROOT)
    installed_ops = verify_registered_domains_and_operations(
        installed_meta["modules"],
        installed_meta["document"],
        expected_domains=expected_domains,
        expected_operations=expected_ops,
    )
    print(
        f"PASS the installed wheel dynamically registers all {len(installed_meta['modules'])} "
        f"v1 domains and {len(installed_ops)} OpenAPI operations"
    )

    version = run(str(venv / "bin" / "looper"), "--version", cwd=work).split()
    assert version[0] == "looper", version
    assert not (venv / "bin" / "loopx").exists(), "the retired loopx alias is installed"
    print(f"PASS the wheel installs the looper command ({' '.join(version)}) and not the retired loopx alias")

    dsn = os.environ.get("LOOPER_TEST_DATABASE_URL")
    if dsn:
        serve_check(venv, work, dsn, expected_operations=installed_ops)
    else:
        print("SKIP serve check: LOOPER_TEST_DATABASE_URL is not set")


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--wheel",
        type=Path,
        help="install this already-built wheel instead of building one from the checkout",
    )
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        if args.wheel is not None:
            wheel = args.wheel.resolve()
            if not wheel.is_file():
                print(f"wheel not found: {wheel}", file=sys.stderr)
                return 2
            install_and_check(wheel, work)
            return 0
        if not (ROOT / "looper/web/dashboard/index.html").is_file():
            print("looper/web/dashboard is not staged; run scripts/stage-dashboard.sh first", file=sys.stderr)
            return 2
        # Build from a clean copy: a checkout's build/ directory can carry
        # files from an earlier build into the wheel and hide a regression.
        src = work / "src"
        for name in run("git", "ls-files", "-z", cwd=ROOT).split("\0"):
            if name and (ROOT / name).is_symlink():
                # A tracked symlink (e.g. a runner directory) stays a link, as in the release checkout's build.
                (src / name).parent.mkdir(parents=True, exist_ok=True)
                os.symlink(os.readlink(ROOT / name), src / name)
            elif name and (ROOT / name).is_file():
                (src / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / name, src / name)
        shutil.copytree(ROOT / "looper/web/dashboard", src / "looper/web/dashboard")
        run("uv", "build", "--wheel", "--out-dir", str(work / "dist"), cwd=src)
        (wheel,) = (work / "dist").glob("looper-*.whl")
        install_and_check(wheel, work)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
