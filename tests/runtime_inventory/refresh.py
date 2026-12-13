"""Refresh the installed-CLI version baseline.

Run from the repository root:

    python -m tests.runtime_inventory.refresh
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from tests.runtime_inventory.ci_pins import preserve_ci
from tests.runtime_inventory.harness import (
    INSTALLED_BASELINE,
    capture,
    installed_executable,
    load_installed,
)
from tests.runtime_inventory.test_inventory import _CLI


def main() -> None:
    current = load_installed()
    root = Path(tempfile.mkdtemp(prefix="inventory-refresh-"))
    for runtime, command in _CLI.items():
        executable = installed_executable(command)
        if executable is None:
            print(f"skip {runtime}: {command} is not on PATH")
            continue
        record = capture(root / runtime, runtime, probe_executable=executable)
        probe = record["installed_probe"]
        if probe["exit_code"] != 0:
            raise SystemExit(
                f"{command} --version exited {probe['exit_code']}; refusing to record it"
            )
        if record["launch_desktop_names"]:
            raise SystemExit(
                f"{runtime} probe names a desktop tool: {record['launch_desktop_names']}"
            )
        version = probe["version"]
        if not version:
            print(f"skip {runtime}: version output is not a public version string")
            continue
        if len(version) > 4000:
            raise SystemExit(f"{runtime} version output is too long to record")
        current[runtime] = preserve_ci(
            current.get(runtime, {}),
            {
                "command": command,
                "version": version,
                "exit_code": probe["exit_code"],
            },
        )
        print(f"recorded {runtime}")
    ordered = {key: current[key] for key in sorted(current)}
    INSTALLED_BASELINE.write_text(
        json.dumps(ordered, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
