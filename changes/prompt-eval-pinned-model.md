### Changed

- **Prompt eval default real-mode model**: pinned the default `--model` of `evals.prompt_regression` (`run` and `dialogs`) from the moving `haiku` alias to `claude-haiku-4-5-20251001` (#2232), renamed the matching committed baselines to `real-claude-haiku-4-5-20251001.json` and `dialogs-real-claude-haiku-4-5-20251001.json`, flagged per-case resolved-model mismatches on the comparison table's first line without counting differing cases as case regressions, and exited non-zero naming the pinned model ID when the pinned model is unavailable or resolves to a different model.
