"""Validate a fresh deployment using the unmodified candidate entry point."""

import argparse
import re
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode

from upgrade import ROOT, Stack, report


def login(stack, user, password):
    return stack.http("POST", "/login", urlencode({"username": user, "password": password}), {
        "Origin": stack.base_url, "Content-Type": "application/x-www-form-urlencoded",
    })


def smoke(stack, image):
    stack.start(image)
    assert stack.exec("id", "-u").stdout.strip() == "10001"
    assert stack.exec("id", "-g").stdout.strip() == "10001"
    assert stack.exec("ps", "-o", "pid=,lstart=", "-p", "1").stdout.strip()
    assert stack.sql("SELECT count(*) FROM schema_migrations").isdigit()
    assert int(stack.sql("SELECT count(*) FROM schema_migrations")) > 0
    assert stack.sql("SELECT count(*) FROM pg_extension WHERE extname='pg_trgm'") == "1"
    assert stack.sql("SELECT rolsuper FROM pg_roles WHERE rolname='looper'") == "f"
    assert stack.http("POST", "/api/v1/system/health", b"{}", {"Content-Type": "application/json"})[0] == 401
    view = stack.exec("looper", "auth", "show-password", "--runtime-root", ROOT).stdout
    user = re.search(r"^  user\s+(\S+)$", view, re.MULTILINE)[1]
    password = re.search(r"^  password\s+(\S+)$", view, re.MULTILINE)[1]
    assert user.startswith("looper-")
    for name in ("operator-token", "operator-password", "sign-in-credentials"):
        assert stack.exec("stat", "-c", "%a:%u", f"{ROOT}/{name}").stdout.strip() == "600:10001"
    status, headers, _ = login(stack, user, password)
    assert status == 303
    cookie = next(value.split(";", 1)[0] for key, value in headers.items()
                  if key.lower() == "set-cookie" and "Max-Age=0" not in value)
    status, _, page = stack.http("GET", "/", headers={"Cookie": cookie})
    assert status == 200 and b"<script" in page
    assert stack.api("system/health", {})["outbound_startup_gate"]["fallback_count"] == 0

    replacement = secrets.token_urlsafe(24)
    rotated = stack.exec("looper", "auth", "set-password", "--runtime-root", ROOT, "--user", user,
                         data=f"{replacement}\n{replacement}\n", check=False)
    assert rotated.returncode == 0
    assert stack.exec("test", "!", "-e", f"{ROOT}/sign-in-credentials").returncode == 0
    assert login(stack, user, password)[0] == 401
    assert login(stack, user, replacement)[0] == 303
    token = stack.token
    stack.stop(False)
    stack.sql("CREATE DATABASE restore_smoke")
    stack.compose("exec", "-T", "postgres", "bash", "-o", "pipefail", "-c",
                  "pg_dump -U postgres -Fc looper | pg_restore -U postgres -d restore_smoke --exit-on-error")
    restored = stack.compose("exec", "-T", "postgres", "psql", "-XAt", "-U", "postgres", "-d", "restore_smoke",
                             "-c", "SELECT count(*) FROM schema_migrations").stdout.strip()
    assert int(restored) > 0
    stack.sql("DROP DATABASE restore_smoke")
    stack.start(image)
    assert stack.token == token
    assert login(stack, user, replacement)[0] == 303
    logs = stack.compose("logs", "looper")
    assert not any(secret in logs.stdout + logs.stderr for secret in (password, replacement, token))
    stack.stop(False)
    stack.compose("run", "--rm", "--no-deps", "-T", "--entrypoint", "looper", "looper",
                  "auth", "clear-password", "--runtime-root", ROOT)
    stack.start(image, expected_error="dashboard password is set")
    stack.compose("run", "--rm", "--no-deps", "-T", "--entrypoint", "looper", "looper",
                  "auth", "set-password", "--generate", "--runtime-root", ROOT)
    stack.start(image)
    assert stack.token == token
    report("Fresh deployment: schema, pg_trgm, UID/GID, readiness, anonymous denial, browser session, "
           "password rotation, password repair, persistent credentials and an isolated restore verified")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-image", required=True)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="looper-smoke-") as tmp:
        stack = Stack(Path(tmp))
        try:
            smoke(stack, args.candidate_image)
        finally:
            stack.close()
