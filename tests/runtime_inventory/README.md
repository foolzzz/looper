# Runtime tool inventory

Each file in `baselines/` is the worker launch contract for one runtime: the
command line, the isolation variables on that command, the tool names the
launch itself names, and the MCP servers that command references.

A desktop or computer-use tool name is absent from those lists. Most runtime
CLIs cannot list their built-in tools without a login or a model call. Those
records say `not listable offline`. That is not a claim that the built-ins
were enumerated. The in-process API runtime is the exception: its platform
tool names are declared in the process, and none of them is a desktop tool.

The same stand-in MCP server is planted in two places. In the operator home
it must not be referenced by an isolated launch. In Looper's own MCP file it
must be referenced by a launch that forwards that file. Pi passes `--no-mcp`
and records the stand-in as skipped. The API runtime has no child process and
does not load it. ACP's command is supplied by the operator, so the record
does not claim that a user-level server is excluded.

Cursor keeps the operator's home. Its baseline is `FAIL` with a known issue.
A green run of that baseline would hide the gap.

A missing runtime CLI skips the installed-CLI check. A tool-list command that
exceeds its deadline fails the test. Regenerating a baseline is a manual
review: a runtime upgrade that changes the launch contract turns the
comparison red.
