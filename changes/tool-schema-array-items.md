### Fixed

- **Tool schemas declare array items**
  ([#2224](https://github.com/foolzzz/looper/issues/2224)): every array in a
  tool schema Looper hands to a model now declares its `items` (room post
  `to`/`files`/`commits`, catalog `roles`, ledger `refs`, settings
  `add`/`remove`). Backends that validate tool declarations strictly, such as
  the Gemini backend behind agy, rejected the whole request with HTTP 400
  before. A test walks every model-facing tool schema and fails on an array
  without `items`. Accepted tool arguments do not change: the tool argument
  check already refused non-string entries in these arrays.
