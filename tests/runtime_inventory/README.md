# Runtime tool inventory

Each file in `baselines/` is one runtime's worker launch contract. Two captures
of the same runtime must be identical, and a fresh capture must match the
committed file. `status`, `user_mcp_excluded`, and `looper_standin_loaded` are
computed from that capture.

What a baseline proves:

- The launch contract's argv, environment assignments, named tools, denied
  tools, and MCP files the argv references contain no desktop tool name. A
  prefixed MCP name (`mcp__<server>__<name>`) counts as its leaf.
- Tools named in `--disallowedTools` are denied. They are not effective tools
  and they are not treated as present.
- For Pi and DSH, the default path is the SDK runner. The baseline is the
  builtin list Python passes to that runner, for the worker launch and the
  read-only launch. A desktop name in either list turns the inventory red.
- For the API runtime, the list is `MANAGER_TOOLS` plus every switch-gated
  tool, each with its switch and the built-in default `enabled: false`. Those
  names are scanned even while the switch is off. Effective tools are the
  tools that are on by default. The record does not read a live service's
  switches. Unset means off.
- A user-level stand-in planted in a throwaway home is not referenced by an
  isolated launch. When the launch keeps the operator home and loads operator
  config, the same stand-in is recorded as loaded. The planted server speaks
  newline-delimited JSON. The harness starts it only in a test. It does not
  move the pointer or call a model.

What a baseline does not prove:

- The Pi or DSH CLI opt-out (`[runtimes] pi` or `dsh` set to `cli`). That
  command is not the default launch, and its tool list is not this record.
- Vendor CLI built-ins that the SDK runner does not pass. A runtime that
  cannot list tools without a login or a model call stays `not listable
  offline`. That is not an enumeration of those built-ins.
- The switches a live service happens to have turned on.

Cursor's launch keeps the operator home, so its baseline is `FAIL`. A green
run of that baseline would hide the gap.

The installed-CLI check compares a fresh capture, including a `--version`
probe under a throwaway home, with the committed baseline. A desktop tool
name in the probe output turns the record red. A missing runtime CLI skips
that check. A skip is not a pass. A list attempt that exceeds its deadline
fails the test. Regenerating a baseline is a manual review: a runtime upgrade
that changes the launch contract turns the comparison red.
