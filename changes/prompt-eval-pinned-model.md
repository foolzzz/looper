### Changed

- **Prompt eval default real-mode model**: pinned the default `--model` of `evals.prompt_regression` (`run` and `dialogs`) from the moving `haiku` alias to `claude-haiku-4-5-20251001` (#2232), renamed the matching committed baselines to `real-claude-haiku-4-5-20251001.json` and `dialogs-real-claude-haiku-4-5-20251001.json`, and flagged per-case resolved-model differences on the comparison table's first line while suppressing regression markers for differing cases and suite-level regression markers when any shared case differs.
