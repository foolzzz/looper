"""Run the installed Looper with the Compose database secret."""

import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import quote

ROOT = "/var/lib/looper"
PASSWORD = Path("/run/secrets/looper_db_password")


def database_url():
    try:
        password = PASSWORD.read_text().rstrip("\n")
        if not password:
            raise ValueError("empty password")
    except (OSError, ValueError):
        sys.exit("Provide a readable, nonempty looper_db_password Compose secret.")
    return f"postgresql://looper:{quote(password, safe='')}@postgres/looper"


SERVE_ARGS = ["serve", "--runtime-root", ROOT, "--host", "0.0.0.0", "--port", "8767"]


def install_agent_clis():
    """Install Claude Code and agy when enabled. A failure must not stop Looper.

    ``LOOPER_AGENT_CLI_INSTALLER`` overrides the installer path for tests only.
    """
    script = os.environ.get(
        "LOOPER_AGENT_CLI_INSTALLER",
        "/usr/local/lib/looper-docker/install_agent_clis.py",
    )
    if not os.path.isfile(script):
        return
    completed = subprocess.run([sys.executable, script, "--on-start"])
    if completed.returncode != 0:
        print("agent-clis: installer failed; starting Looper anyway", file=sys.stderr)


def main():
    install_agent_clis()
    os.environ["LOOPER_DATABASE_URL"] = database_url()
    os.execvp("looper", ["looper", *SERVE_ARGS])


if __name__ == "__main__":
    main()
