### Added

- **Universal per-session prompt snapshot & inspector** (#2732): added Migration `2980` (`session_prompt_snapshots`) reusing `llmrec_blobs` for content-hash deduplication and secret scrubbing, source-side capture of `effective_system_prompt` (chunked by source), Turn-1 `first_user_prompt`, and honest runtime `delivery_mode` across Bot chats, Task Coordinators, and Live Workers, exposed via `POST /api/v1/sessions/prompt_inspect`, `loopercli sessions prompt-inspect`, and the Web `SessionPromptInspector`.
