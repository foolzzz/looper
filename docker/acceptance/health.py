"""Use the application's current readiness check, with a pre-gate wheel adapter."""

import os
from pathlib import Path
import sys

sys.path.insert(0, "/opt/looper-compose")
from health import check

if not Path("/var/lib/looper/acceptance/sigterm-ready").is_file():
    raise SystemExit(1)
check(require_gate=os.environ["ACCEPTANCE_PHASE"] == "candidate")
