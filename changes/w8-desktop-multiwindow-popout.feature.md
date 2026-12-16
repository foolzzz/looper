### Added

- **Desktop multi-window pop-out registry and Web pop-out triggers**: added a keyed `PopoutRegistry` and LRU-32 `PopoutBoundsStore` in Looper Desktop with same-origin `?popout=1` interception, shared server session partitions, and notification focus suppression across popped-out windows, paired with a reusable `<PopoutButton />` trigger mounted in the User Gates header and Live Preview toolbar (with browser `window.open` fallback).
