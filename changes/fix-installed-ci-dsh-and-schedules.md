### Fixed

- **DSH 0.3.0-rc.4 bootstrap MCP startup and installed runtime tests**: Read `ctx.tools.registrations.getAll()` when available in `dsh_bootstrap.mjs` during MCP bridge startup so concurrent Cordis activation before `tool-registry-native` sets a root registry does not fail with `ToolRegistryUnavailableError`, pin `@deepseek-ai/dsh@0.3.0-rc.4` in `.github/workflows/installed-tests.yml`, and align the DSH MCP and schedule ownership browser tests with DSH 0.3.0-rc.4 and editable schedule dispatch owners.
