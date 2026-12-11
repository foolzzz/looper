### Added

- **Agy platform-tools launch mode (`LaunchMode.PLATFORM_TOOLS`):** Routed and restricted Manager sessions can now run on the Agy runtime (`agy acp`). Restricted Agy Manager launches omit `additionalDirectories`, pass `--include-default-customizations=false`, write a strict `antigravity-cli/settings.json` (`0o600`) in the private `--gemini-dir`, enforce a fail-closed ACP permission allowlist permitting only the session's configured MCP servers (and their lazy schema files under `<gemini-dir>/antigravity-cli/mcp/<server>/`), and fail closed if any unapproved tool call completes.
