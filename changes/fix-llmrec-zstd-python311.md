### Fixed

- **LLM request recording (`zstd` decompression on Python 3.11-3.13)**: declare
  `zstandard` as a runtime dependency for Python `<3.14`, decode streaming
  `zstd` frames without a frame content-size header and multi-frame `zstd`
  payloads via `decompressobj()`, and fall back to `zstandard` in
  `_ResponseBuffer` so `Content-Encoding: zstd` requests (such as Codex
  `/backend-api/codex/responses`) and responses are parsed instead of recording
  `body_encoding_unparsed` gaps.
