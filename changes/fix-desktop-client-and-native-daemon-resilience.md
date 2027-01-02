### Fixed

- **Desktop client & native macOS daemon resilience**:
  - Serialized desktop daemon startup with an exclusive instance lock, switched liveness probing to a non-mutating UDS connect check, and verified socket inode ownership before unlinking on startup or shutdown so probe timeouts never remove an active listener.
  - Rolled back newly opened native daemon sessions immediately on response write failure, bounded unconfirmed sessions with a short pending lease promoted on first valid RPC, and propagated `machine.lease` write/fsync and renew failures explicitly.
  - Rolled back newly created Embedded Browser tabs and SSH port forwards on initial navigation failure, and deduplicated concurrent remote preview stop requests by forward ID.
  - Guarded server switching, summary/fleet polling, and Quick Ask reply streams with connection generations and window liveness checks so stale snapshots or closed-window streams cannot overwrite active state or leak orphaned connections.
  - Coalesced concurrent multi-window local session recoveries onto one cookie exchange and added explicit versioned format prefixes to `safeStorage` token persistence so availability transitions never corrupt cached tokens.
  - Hardened Desktop SSE handling to advance `Last-Event-ID` only on complete non-handshake frames, validate `text/event-stream` headers with heartbeat idle timeout reconnection, cap coalesced refresh debounce latency with a max-wait window, reconcile non-terminal Quick Ask EOF against message history, and send reply stream resume cursors via `Last-Event-ID` header only.
