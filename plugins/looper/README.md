# Looper plugin

A skill, `looper-skill`, that lets a coding agent hand a piece of work to the Looper running on your machine and follow it, using only the `loopercli` command: submit through the Looper Manager, answer its questions, start, stop and change tasks, check status, pipeline and gates.

The canonical copy of the skill is `looper/skill/looper-skill/SKILL.md`, shipped in the `looper` wheel; the copy in this plugin is byte-for-byte the same.

## Prerequisites

- `looper serve` is running (if it does not start, `looper doctor` says why).
- A token from Settings → API clients in the dashboard.
- `loopercli login` has stored that token (it reads the token from stdin or a prompt, never from an argument).

`loopercli whoami` tells you whether all three hold.

## Install

**Claude Code**

```
claude plugin marketplace add foolzzz/looper
claude plugin install looper@looper
```

From a checkout of this repository: `claude --plugin-dir plugins/looper`.

**Claude Code, Codex and DSH (DeepSeek Harness)**

```
loopercli skill install              # claude, codex and dsh, whichever are present
loopercli skill install --agent codex
loopercli skill status
loopercli skill uninstall --agent codex
```

`install` links the packaged skill directory into the agent's user-level skill directory, so upgrading Looper in place updates the skill (after moving Looper to a new install location, run `install --force` again to repoint the link); `--copy` copies it instead (`status` flags a stale copy, and `install` refreshes it). It runs only when you ask, creates only the `skills` directory (never the agent's own home: an agent that is not installed is reported and skipped), and never overwrites or removes anything that is not its own link or copy. A copy carries a manifest of the files it wrote: if you edited one or added files, `install` and `uninstall` refuse and name them, and with `--force` only the files install wrote are replaced or removed (yours stay). `--force` also replaces a link pointing elsewhere. A stale copy is refreshed in place.

Before changing a target, `install` and `uninstall` check that the whole change can be made (permissions, a file where a directory is needed or the reverse); if not, they name what is in the way and leave that target as it is. If something still fails, they list the items, keep the copy's marker so you can finish with `--force`, and exit non-zero. With several agents, each one is reported. A `skills` directory that is itself a link (for example into your dotfiles) is followed; links below the skill directory are never followed.

| `--agent` | Directory | Override |
|---|---|---|
| `claude` | `~/.claude/skills/looper-skill` | `CLAUDE_CONFIG_DIR` (not verified on a real Claude Code) |
| `codex` | `~/.codex/skills/looper-skill` | `CODEX_HOME` |
| `dsh` | `~/.dsh/skills/looper-skill` (read by DSH only) | `DSH_HOME` |
| `agents` | `~/.agents/skills/looper-skill` (shared: read by DSH and by Codex) | `DSH_AGENTS_HOME` |

`--agent all` installs claude, codex and dsh. The shared `agents` directory is for when you want one copy for Codex and DSH instead; installing both gives them two copies, and `status` warns about it. Verified with codex-cli 0.172.0 (`codex debug prompt-input` lists the skill from `$CODEX_HOME/skills` and from `~/.agents/skills`) and with the DSH skill provider (`@deepseek-ai/dsh-skill-filesystem`, both `~/.dsh/skills` and `~/.agents/skills`). On Claude Code 2.1.327 a symlinked skill directory under `~/.claude/skills` was observed to be discovered; `CLAUDE_CONFIG_DIR` for skills and whether Claude Code reads `~/.agents/skills` are not verified.

**OMP and others**

`loopercli skill path` prints the directory of the packaged skill (`loopercli skill show` prints its `SKILL.md`). No OMP skills directory could be confirmed, so reference `SKILL.md` from your instruction file (`AGENTS.md`) instead.
