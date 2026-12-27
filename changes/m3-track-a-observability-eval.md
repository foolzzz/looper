### Added

- **Intelligence-loop observability, 4-cause `unpriced_runs` diagnosis, and failure-to-eval flywheel (Migration 2890)**:
  - Added Migration `2890` (`intelligence_loop_observability`) creating `bot_memory_telemetry_events`, `eval_flywheel_exports`, and `routing_circuit_breaks` with zero-sequence deterministic primary keys and full bridge-upgrade parity.
  - Added operator-only endpoints and CLI commands `metrics.intelligence_loop` (`/api/v1/metrics/intelligence_loop`), `metrics.unpriced_runs_diagnose` (`/api/v1/metrics/unpriced_runs_diagnose`), `eval_flywheel.export_task_case` (`/api/v1/eval_flywheel/export_task_case`), and `eval_flywheel.list_exports` (`/api/v1/eval_flywheel/list_exports`).
  - Added fail-open bounded telemetry hooks in Bot operational memory and 3am Tidy-up for 4-tier memory hit rate, 6 deterministic guardrails, operator false-positive override rate, and Tidy-up undo rate.
  - Added a deterministic zero-LLM CI gate (`tests/test_eval_flywheel_ci_gate.py`) and schema (`evals/prompt_regression/flywheel_cases/schema.json`) enforcing schema conformance and public-repo privacy red-lines on exported regression cases.
  - Added a lazy-loaded Intelligence Loop Observability panel to the Dashboard with collapsible 4-cause `unpriced_runs` diagnosis and 1-click redacted eval case export.
