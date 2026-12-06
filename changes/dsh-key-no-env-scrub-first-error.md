### Fixed

- **DSH tool-less roles keep the provider key out of the child environment** (`looper/agents/runtimes/dsh.py`, `looper/agents/runtimes/dsh_runner.py`, `looper/agents/runtimes/dsh_bootstrap.mjs`): `[runtimes] dsh = "runner"` and `[runtimes] dsh = "cli"` both omit it. The child reads the key from an inherited descriptor at process start, before its packages load, and supplies it through the credentials service.
- **The first upstream error is scrubbed before it is stored or emitted** (`looper/agents/runtimes/dsh.py`, `looper/agents/single_run.py`, `runners/dsh/src/failure.ts`, `runners/dsh/src/provider.ts`, `runners/dsh/src/turn.ts`): the raw key and the encodings an error can echo are removed from the message and from every other error field, on the CLI path and the runner path, including an attempt that is not retried.
- **The DSH session and its bash command each drop provider-key variable names** (`runners/dsh/src/session.ts`, `runners/dsh/src/exec.ts`, `runners/dsh/src/key-env.ts`).
- **The inherited descriptor is readable only by that child.** The key is not kept for a later launch, and a key that does not fit in one bounded write is refused.
- **Encoded forms are registered for DSH only.** Other runners keep the previous diagnostic text for a secret registered as itself.
