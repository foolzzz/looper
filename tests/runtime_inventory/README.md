# Runtime tool inventory

Each file in `baselines/` is one runtime's worker launch contract. Two captures
of the same runtime must be identical, and a fresh capture must match the
committed file. `status`, `user_mcp_excluded`, and `looper_standin_loaded` are
computed from that capture.

What a baseline proves:

- The launch contract's tool flags, named tools, denied tools, SDK builtin
  lists, platform tools, and switch-gated tools contain no desktop tool name.
  So do environment assignment values on the command, `env` objects in
  referenced JSON files, and tool allow-lists in MCP files the argv references
  (`alwaysAllow`, `allowedTools`, `enabledTools`, `autoAllow`). A prefixed MCP
  name (`mcp__<server>__<name>`) counts as its leaf.
- Tools named in `--disallowedTools` are denied. They are not effective tools
  and they are not treated as present.
- For Pi and DSH, the default path is the SDK runner. The baseline is the
  builtin list Python passes to that runner, for the worker launch and the
  read-only launch. A desktop name in either list turns the inventory red.
- For the API runtime, the list is `MANAGER_TOOLS` plus every switch-gated
  tool group the registration can expose, each with its switch and the
  built-in default `enabled: false`. The groups are the tool objects
  `ManagerOps.current_scope` and `current_listing` reference, including
  chat-session tools behind `manager.session_tools.enabled`. A tool added to
  one of those collections is recorded without a second list of names. Those
  names are scanned even while the switch is off. Effective tools are the
  tools that are on by default. The record does not read a live service's
  switches. Unset means off.
- A user-level stand-in planted in a throwaway home is not referenced by an
  isolated launch. When the launch keeps the operator home and loads operator
  config, the same stand-in is recorded as loaded (no runtime does today). The
  planted server speaks newline-delimited JSON. The harness starts it only in a test. It does not
  move the pointer or call a model.

What a baseline does not prove:

- The Pi or DSH CLI opt-out (`[runtimes] pi` or `dsh` set to `cli`). That
  command is not the default launch, and its tool list is not this record.
- Platform tools Pi or DSH send with each prompt. The baseline records the
  SDK runner's builtin list, not that per-prompt list.
- Planner, Worker, and Reviewer platform tools. The API record lists the
  Manager's tools.
- Vendor CLI built-ins that the SDK runner does not pass. A runtime that
  cannot list tools without a login or a model call stays `not listable
  offline`. That is not an enumeration of those built-ins.
- The switches a live service happens to have turned on.

Cursor Agent's capture is pinned to macOS, where the launch gets a private
HOME and loads none of the operator's MCP servers. Elsewhere the adapter keeps
the operator HOME and refuses to start while the operator's Cursor MCP file
configures servers; a test covers that refusal. The baseline therefore does not
depend on the host that captured it.

Every capture runs a `--version` probe and stores its version string and
exit code in `cli_probe`. The installed-CLI check runs a second `--version`
probe of the real CLI under a throwaway home. `baselines/installed.json`
records that version string and exit code. A runtime the installed workflow
installs also records a `ci` object: the npm package and the exact version.
An ordinary test parses that workflow as YAML and reads every step `run`
script after shell comments are removed. It enumerates every package on
every global `npm install`, `npm i` or another npm install alias (`-g` or `--global`, flags in any
order, more than one package on a command). Each package must be exactly
one baseline runtime's `ci` package at that recorded version. A
commented-out install does not count. The test fails and names the line
when it does not understand an install: an unknown form, a variable or
matrix version, a package that is not a baseline runtime, or the same
package installed more than once. `LOOPER_INSTALLED_BASELINE` selects the `ci` version only when
its value on the step that runs the installed tests is `ci`. A job-level
value counts when that step inherits it. A value on another step does not.
Any other run expects `version`. A different local version fails until the
baseline is refreshed (`python -m tests.runtime_inventory.refresh`);
refresh rewrites `version` and leaves `ci` in place. A non-zero exit
fails. A desktop tool name in either probe's output turns the record red. A
missing runtime CLI skips that check. A stand-in the test session places on
PATH is not an installed CLI, and the check skips it. A skip is not a pass.
A list attempt that exceeds its deadline fails the test. Regenerating a
baseline is a manual review: a runtime upgrade that changes the launch
contract or the installed version turns the comparison red.
