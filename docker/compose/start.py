"""Run the installed Looper with the Compose database secret."""

import os
from pathlib import Path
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


def main():
    os.environ["LOOPER_DATABASE_URL"] = database_url()
    os.execvp("looper", ["looper", *SERVE_ARGS])


if __name__ == "__main__":
    main()
