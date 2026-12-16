#!/bin/sh
# Container entrypoint. Installer logs go to stderr and must not stop Looper.
# LOOPER_AGENT_CLI_INSTALLER overrides the installer path for tests only.
installer="${LOOPER_AGENT_CLI_INSTALLER:-/usr/local/lib/looper-docker/install_agent_clis.py}"
python "$installer" --on-start || echo "agent-clis: installer failed; starting Looper anyway" >&2
exec looper "$@"
