### Added

- **macOS Desktop per-Bot operational memory client**: add typed core API wrappers (`desktop/src/core/bot-memories.ts`) for `/api/v1/bots/memories/{list,get,update,undo,tidy,converge}` with structured `BotMemoryConflictError` optimistic-lock conflict details, graceful `404`/`not_found` fallback against older Looper servers, and `#employee` Bot Memory Studio navigation helpers (`desktop/src/core/session-routing.ts`) aligned with Wave 3 (#2653).
