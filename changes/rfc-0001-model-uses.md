### Internal

- **RFC 0001: model uses are configurable** ([#2177](https://github.com/foolzzz/looper/pull/2177)): adds `rfc/0001-model-uses-are-configurable.md` and its module-level static check (`tests/test_model_use_launch_sites.py`), while documenting the static check's known gaps (untyped-helper `replace` dict/`**changes` updates, local `replace` aliases, `functools.partial`, `getattr`, and reflective `Launch` lookups) for runtime enforcement at the `Launch` construction boundary in [#2205](https://github.com/foolzzz/looper/issues/2205).
