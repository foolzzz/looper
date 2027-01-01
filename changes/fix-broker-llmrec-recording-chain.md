### Fixed

- **Credential Broker and `llmrec` recording proxy chaining**: chain `child -> llmrec -> Host Credential Broker -> upstream` when both Credential Broker and `llmrec` request recording are enabled, add `llmrec` recording support for DSH ACP and live worker sessions, and preserve zero plaintext secrets in child environments and recorded `llmrec` headers.
