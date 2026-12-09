### Changed

- **Faster server startup and upgrade restarts** (Refs #2306):
  - Skip reading `web/` source files during `manifest_from_directory` when `web/dist/.source-fingerprint` is present (while still verifying built assets under `web/dist/` byte-for-byte), read manifest files concurrently, and hash each canonical file path once.
  - Begin warming `code_manifest` concurrently at the start of `looper serve`, run Codex/Grok/coco login home inspections concurrently off the event loop (before `reclaim_unused`), probe enabled Lark bot profiles concurrently while deduplicating shared profiles and reusing the fresh startup identity cache on the first registration pass, and defer already-registered coco model catalog warming until after HTTP starts listening.
