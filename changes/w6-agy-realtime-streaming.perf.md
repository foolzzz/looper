### Changed

- **Real-time ACP streaming and workspace hook scan caching**: resident ACP sessions now stream `text_delta` and `thinking_delta` `stream_event` updates per chunk instead of buffering until turn completion, and Agy's `workspace_hooks_refusal` caches clean descendant scans with stat-based immediate invalidation to eliminate multi-second per-turn preflight stalls.
