### Added

- **NAT-friendly GitHub pull sync & deterministic human correction capture**: added read-only incremental cursor-based GitHub issue/PR synchronization (`looper/agents/github_pull_sync.py`) routing normalized events through `inbound_bus` without requiring public webhooks, and deterministic human correction capture (`looper/agents/correction_capture.py`) that strips volatile task tokens and credentials, attaches mandatory provenance, persists strictly `PENDING` learning proposals, and runs Rule-of-Three repeat-correction detection.
