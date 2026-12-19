### Added

- **Lark Bot native CardKit v1 streaming & fast inbound/outbound**:
  - Added CardKit v1 streaming card lifecycle (`POST /open-apis/cardkit/v1/cards`, `PUT .../elements/{element_id}/content`, `PATCH .../settings`) to `LarkApi` and `BotTransport` with one-time automatic fallback to interactive card `PATCH` on unsupported/permission errors.
  - Enabled `single_card_streaming` by default on `BotTransport` (keeping `CliTransport` off) with live `thinking_delta` tail preview (auto-collapsed once answer text arrives), immediate `tool_start` indicators, 250ms CardKit / 1.2s PATCH throttling with monotonic sequence numbers, in-place finalization, and clean >28KB overflow chunking.
  - Moved cold group `_sender_name()` lookup out of `_ingress_lock` (using `asyncio.timeout`), fired ack reactions before background PG persistence, attached `delivery="steer"` on active-turn follow-ups (unless prefixed `/queue`), skipped ignored `STATUS_UPDATE` / `merged_ack` envelopes before redaction, and refactored `_outbound_loop` to per-`chat_id` concurrent workers with strict per-chat FIFO ordering.
