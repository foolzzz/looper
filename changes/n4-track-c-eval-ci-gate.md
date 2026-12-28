### Added

- **Deterministic zero-LLM eval flywheel CI gate for N1–N3 regression invariants**:
  added 5 public-safe, redacted regression cases under
  `evals/prompt_regression/flywheel_cases/` (`room-peer-ack-loop-guard`,
  `terminal-task-wake-rejection`, `remote-exec-broker-fail-closed`,
  `browser-verify-console-error-blocks-merge`, and
  `unpriced-runs-four-cause-diagnosis`), backed by real zero-LLM backend
  contract verifiers in `evals/prompt_regression/flywheel_contract_runner.py`
  and bidirectional `evals/README.md` count verification in
  `tests/test_eval_flywheel_ci_gate.py`.
