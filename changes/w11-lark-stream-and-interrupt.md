### Added

- **Lark single-card in-place replies, >4,000-char folding, and operator DM gate shortcut**: added `looper/agents/channels/lark_single_card.py` and wired it into `LarkChannelAdapter` for 1.5s throttled/coalesced in-place card updates with automatic fallback to normal replies, balanced-fence folding for cards over 4,000 characters, and unambiguous operator DM approval/rejection phrases resolving a single active pending `UserGate` directly.
- **Graceful runtime interrupt RPC (`1.5s` timeout)**: added bounded `asyncio.timeout(1.5)` graceful `turn/interrupt` JSON-RPC handling for Codex app-server sessions and `abort` / `session/cancel` RPC handling for Pi/DSH runner sessions before falling back to force-kill/invalidation.
