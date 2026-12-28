### Fixed

- **Remote execution setting toggle**: fixed `looper.db.execution_hosts.set_remote_execution_enabled()` calling nonexistent `db_system_settings.set_settings(...)` instead of `put_settings(...)`, and added round-trip unit and PostgreSQL integration tests.
- **Eval flywheel redaction and zero-LLM CI gate**: sanitized full task failure excerpts in `eval_flywheel.export_task_case()`, rejected missing `repo_root` before writing local files in `repo_evals` mode, enforced fail-closed `contract_target` and `redaction_sha256` checks in `tests/test_eval_flywheel_ci_gate.py`, and added two generic redacted flywheel regression cases under `evals/prompt_regression/flywheel_cases/`.
