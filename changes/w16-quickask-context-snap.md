### Added

- **Desktop Quick Ask on-demand foreground context snap**: added an opt-in `+ Context` / `+ 附带上下文` chip bar to Quick Ask that captures the previous foreground app (macOS, non-blocking with an 800ms timeout and graceful permission fallback), clipboard text (with automatic secret redaction and 4,000-character truncation), and clipboard image dimensions on demand, attaching only explicitly toggled chips as a structured `[Context Snapshot]` block when sending.
