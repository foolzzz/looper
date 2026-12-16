### Fixed

- **Nested session pooled OAuth credential resolution**: normalize nested Manager (`manager-sessions/<digest>`), Task Manager (`task-managers/<task_id>`), and Explorer (`explorer-homes/<agent_id>`) session roots back to the top-level `<runtime_root>/.local/accounts` vault during pooled credential staging and CAS refresh write-back across Agy, Codex, and Grok runtimes.
