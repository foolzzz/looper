"""Validate the standalone override and read the version for the image smoke test."""

import re
from pathlib import Path

import yaml


def main():
    root = Path(__file__).parent
    override = yaml.safe_load((root / "compose.override.yaml").read_text())
    if override != {
        "services": {"looper": {
            "image": "looper:claude-code",
            "environment": {
                "LOOPER_INSTALL_CLAUDE_CODE": "0",
                "LOOPER_INSTALL_AGY": "0",
            },
            "volumes": ["claude_config:/var/lib/looper-cli/claude"],
        }},
        "volumes": {"claude_config": None},
    }:
        raise SystemExit("Expected only the Claude Code image and its dedicated named volume")
    versions = re.findall(r"^ARG CLAUDE_VERSION=(.*)$", (root / "Dockerfile").read_text(), re.MULTILINE)
    if len(versions) != 1 or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", versions[0]):
        raise SystemExit("Claude Code must pin one exact version")
    print(versions[0])


if __name__ == "__main__":
    main()
