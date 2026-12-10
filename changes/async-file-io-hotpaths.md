### Changed

- **Offloaded hot-path synchronous file I/O from the asyncio event loop**: migrated 77 blocking filesystem calls across HTTP static serving, v1 API domains, agent turn/spawn lifecycle, Lark attachment downloads, runtime launch and runner supervision, knowledge/library/vault/room/consult/subagent helpers, and ops modules onto `looper.agents.file_io` and worker-thread helpers, lowering the async file-I/O ratchet allowlist from 240 to 163 entries.
