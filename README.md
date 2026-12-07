<div align="center">

<h1>Looper</h1>

**A self-hosted, planner-driven multi-agent system for orchestrating coding agents.**

A Manager takes your requests, a Planner per task plans and accepts the work,
and Workers and Reviewers carry it out on the agent runtimes you register.
A web dashboard shows all of it live.

English · [中文](README.zh-CN.md)

</div>

---

## What is Looper

Looper runs on your own machine and turns a request into planned, reviewed
work done by coding agents. It keeps its state in PostgreSQL, so tasks,
sessions and schedules carry on after a restart.

- A **Manager** talks to you in the dashboard chat, Lark, Telegram or the CLI
  and API. It creates projects, tasks and schedules, and reports a task's
  progress and result in the chat the task came from.
- Each started task gets its own **Planner**. It breaks the request into
  steps, dispatches them, and accepts, retries or replans after each result.
- **Workers** carry out the steps and **Reviewers** check them. Every role
  runs on an Agent Profile: a runtime, an LLM provider and a model. The
  runtimes are Claude Code, Codex, Cursor Agent, Grok, Coco (TRAE CLI), OMP,
  Pi and DSH; the Manager can also run on the in-process Model API runtime.
- The **dashboard** shows tasks, plans, running agents, transcripts and spend
  as they happen, and holds the configuration.

```
You ─→ dashboard chat · Lark · Telegram · loopercli / API
         │
      Manager        talks to you; creates projects, tasks and schedules
         │
      Planner        one per task: plans the steps, dispatches them,
         │           accepts, retries or replans after each result
    ┌────┴────┐
 Workers   Reviewers do and check the steps, and message each other in the
                     task's room; each runs on its Agent Profile's runtime:
                     Claude Code, Codex, Cursor Agent, Grok, Coco, OMP, Pi, DSH
```

### Key Features

**Tasks and workflows**

- **Tasks and projects**: Create a task in the dashboard or from chat, review
  it, then start it; stop it, resume it from its saved plan or start it over.
  A project holds a default directory, a background and knowledge documents;
  each task keeps a journal of steps, decisions and your instructions that its
  Planner reads every turn, across restarts and new sessions
- **Workflow presets**: Reusable presets fix a task's roles and Agent
  Profiles, review panels with required and suggestion seats, adjudication of
  review findings, read-only verification rounds and dependency conditions,
  and end the result with a process record. A Planner can also stop at a
  user gate for a decision only you can make
- **Agent room**: A task's Planner, Workers and Reviewers message each other
  in the task's room. On runtimes that support it, a message is delivered
  into the running agent; the others read their inbox
- **Schedules**: Agent schedules start a full task on a cron rule, with a
  gate command, overlap and catch-up rules, spend caps and alerts to Telegram
  or Lark. Command schedules run a shell command with no agent or model
  spend, and their runs outlive a server restart

**Agents**

- **Runtimes, providers and profiles**: An Agent Profile pairs a runtime
  with an LLM provider (the runtime's own login, or an API key for an
  Anthropic- or OpenAI-compatible endpoint, with presets for common vendors),
  a model and a thinking effort. Every run records its tokens and, when its
  model has a price, its cost
- **Profile fallback chains**: A profile can name a fallback, up to three
  hops. A Worker or Reviewer whose run fails to launch or exits before any
  model output moves to the next profile within the same attempt
- **Layered settings**: Set the harness prompt, agent, environment and
  per-run spend cap for the whole system, a role, a project or a role in a
  project, and let a task choose its own agents; the dashboard shows which
  layer each value comes from
- **Capability catalog**: Plugins, skills and MCP servers, imported from this
  machine, uploaded, taken from git or written in Looper, then installed
  globally or in one project for the roles you choose
- **Local gateway and request recording**: Claude Code can run an
  OpenAI-compatible Chat Completions model through Looper's local gateway.
  Request recording keeps the model requests of Claude Code and Model API
  runs (Claude subscription runs only when you opt in), which a run's history
  shows and exports

**Channels and operations**

- **Channels and CLI**: The dashboard chat, plus Telegram and Lark bots that
  pass on only the senders they list; scenario Managers can have bots of
  their own. Images and files sent in the dashboard chat or Lark reach the
  Manager as attachments. `loopercli` runs every v1 operation from a shell,
  chat and task waits included, and ships a skill that teaches coding agents
  to use it
- **Service and upgrades**: `looper service` runs Looper under launchd or
  systemd. `looper service upgrade` drains and restarts only what changed;
  with keeper mode on, a control-plane upgrade keeps running Workers and
  Reviewers through the restart. Each schema change is preceded by a
  verified database backup, and the agent configuration moves to another
  machine as one file

## Quick Start

### Prerequisites

- Python 3.11+
- PostgreSQL (any instance; the Docker example below starts one)
- At least one agent runtime installed and signed in. Claude Code runs every
  role until you select another Agent Profile in Settings → Roles; Codex,
  Cursor Agent, Grok, Coco, OMP, Pi and DSH are found on the server's `PATH`
  (see [Agent Configuration](#agent-configuration))
- Recommended: git 2.40+, so parallel steps can work in separate worktrees
- Optional, for the Lark channel: `lark-cli` on `PATH` and signed in
- From source only: [uv](https://docs.astral.sh/uv/) and Node.js 22+ (for
  building the dashboard)

### 1. Install

```bash
curl -fsSL https://raw.githubusercontent.com/foolzzz/looper/main/install.sh | bash
```

`install.sh` installs the wheel of the latest GitHub release, dashboard
included, with uv, pipx or pip. Run it again to upgrade.

To run from a checkout instead:

```bash
git clone https://github.com/foolzzz/looper.git && cd looper
uv sync
cd web && npm install && npx vite build && cd ..
```

and run the `looper` commands below as `uv run looper ...`.

### 2. Database

```bash
# Start PostgreSQL (if using Docker)
docker run -d --name looper-postgres \
  -e POSTGRES_DB=looper \
  -e POSTGRES_USER=postgres \
  -e POSTGRES_PASSWORD=postgres \
  -p 54329:5432 \
  postgres:16

# Write the ops file (mode 0600, in a directory only you can enter)
mkdir -m 700 -p ~/.looper/ops
cat > ~/.looper/ops/server.toml <<'EOF'
[database]
url = "postgresql://postgres:postgres@localhost:54329/looper"
EOF
chmod 600 ~/.looper/ops/server.toml
```

Then run `looper doctor`. It checks PostgreSQL, Claude Code and the other
runtimes' logins, the enabled channels, `pg_dump` and git, and prints the fix
for anything missing. Like the other runtimes, Claude Code is checked only
while an Agent Profile in use runs on it: before you choose another profile
in Settings → Roles, every role runs the built-in Claude Code one.

> **Upgrading an old install only.** An install that still sets the
> database URL as a variable (`LOOPER_DATABASE_URL`, or the older
> `LOOPX_DATABASE_URL`, in the shell or `.env`) can run
> `looper config init-ops` once instead of writing the file by hand. It
> writes the file from the values in effect, mode 0600, and refuses to
> overwrite a file that exists. An existing database keeps its name.

### 3. Run

```bash
looper serve
# Dashboard at http://127.0.0.1:8767

# In another terminal: open it in this machine's browser, signed in
looper dashboard
```

The schema is applied automatically on first startup. Open the dashboard,
create a project and a task, or ask the Manager in Chat. Telegram and Lark
need no flags; turn them on from the Settings page (see
[Channels](#channels)).

Moving to a new machine needs the running service. `loopercli config export
looper-config.json` writes `looper-config/v4` (secrets become placeholders;
`--include-projects` adds projects). `loopercli --json config import
looper-config.json` previews it, and `loopercli config import --apply
<import_id>` writes it. Both need the operator token (`--operator-token-file`,
default stdin). Settings does both too, under "Move to another machine".
`looper config` only writes the ops file (`init-ops`). A file that is not
`looper-config/v4` is refused before anything is written. Import an older file
on v2.13.165, upgrade that installation and database, then export v4 with this
release. v2.13.165 may still export v3, so exporting there again does not
produce v4. A disposable v2.13.165 installation can do the import.

### 4. Run as a service

```bash
looper service install     # --port, --runtime-root, --config, --label, --env NAME
looper service status      # installed, running, PID, last exit, log, POST /api/v1/system/status
looper service restart     # e.g. after pulling new code
looper service upgrade     # --dry-run, --to <git ref | wheel>: drain, install, restart what changed
looper service uninstall
```

`install` runs `looper serve` in the background: a launchd LaunchAgent on macOS,
a systemd user unit on Linux. It starts at login, starts again after a crash,
and logs to `<runtime root>/logs/serve.log`. The unit runs the `looper` that ran
`install` (in a checkout, `.venv/bin/looper`) in the current directory, as
`looper serve --config <ops file> --runtime-root <root>`, both absolute.
`--port` is added only when you passed `--port`, or when the unit already
installed had one and the file names no port. It refuses when there is no ops
file, and while a setting still comes from an environment variable (run
`looper config init-ops`, then remove the variable). It copies `PATH`, `TZ`,
locale, proxy and CA-certificate variables, the runtimes' directories and
logins (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `GROK_HOME`, `ANTHROPIC_API_KEY`,
`ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, the Anthropic model variables,
`CODEX_API_KEY`, `XAI_API_KEY` and the others in `child_env.RUNTIMES`),
`LOOPER_TELEGRAM_BOT_TOKEN`, and each `--env NAME`. It no longer copies every
`LOOPER_*`, `LOOPX_*`, `ANTHROPIC_*` and `LARK_*` variable, and the report
names the ones it left out. `--env` with an ops variable is refused. Run
`install` again to replace the unit: a database URL an old unit carried is
then gone. The unit file stays mode 0600, because it can hold API keys. Edit
the ops file and restart the server to apply a setting. On Linux, `loginctl
enable-linger $USER` keeps it running without a login session.

### Backups when upgrading

`looper serve` applies the schema at every start, and an upgrade may drop
columns or tables. When the schema is about to change, serve first writes a
`pg_dump` backup to `~/.looper/backups/` (the runtime root's `backups/`, newest
5 per database kept) and logs how to restore it; a new, empty database needs
none. The dump keeps every table's schema and leaves out the rows of
`source_events`, the only message-stream table that stores message bodies
(`text` and `body`). `event_sources`, `source_chats`, `source_threads`,
`source_people` and `source_runs` are metadata and cursors; their rows stay,
so a restore still has the chats those events reference. Delivered subscription
output stays too. Looper appends `--exclude-table-data=source_events` to its
own `pg_dump` and to a `backup.command` whose program is `pg_dump`, including
`docker exec ... pg_dump`. A command that is not `pg_dump` is run as given and
has to exclude that data itself. It uses the `pg_dump` on PATH, or the one
`[backup] pg_dump` in the ops file names, which must be at least the server's
major version (`looper doctor`
checks it; on macOS, `brew install libpq` and put `$(brew --prefix libpq)/bin`
on PATH). With PostgreSQL in Docker, set `[backup] command` to an argv array
and dump inside the container (`{dbname}` and `{user}` are filled in):

```toml
[backup]
command = ["docker", "exec", "looper-postgres", "pg_dump", "--format=custom", "-U", "{user}", "{dbname}"]
```

The dump must also be listed back to prove it is readable. That is done by the
`pg_restore` beside `pg_dump` (else on PATH). For a `command` of the form
`docker exec [options] <container> pg_dump ...` Looper lists it with
`docker exec -i <container> pg_restore --list`, the dump on stdin; no local
`pg_restore` is needed. Any other command without a local `pg_restore` needs
`[backup] verify_command`, an argv that reads the dump on stdin and lists it
like `pg_restore --list`:

```toml
verify_command = ["docker", "exec", "-i", "looper-postgres", "pg_restore", "--list"]
```

`looper doctor` and the startup log say which verifier is used.

A daily backup of `source_events` (schema and rows, the original text included)
is off until the ops file asks for it. There is no environment variable:

```toml
[backup]
messages = "daily"
```

`looper serve` then writes `looper-<database>-<UTC stamp>.messages.dump` in the
same `backups/` directory, at most once a day, and keeps the newest
`messages_keep` copies (an integer from 1 to 60, default 7):

```toml
[backup]
messages = "daily"
messages_keep = 30
```

Each copy is a `pg_dump` of `source_events`, so the disk cost grows with the
message history: up to `messages_keep` times the size of one daily dump. To
purge, lower `messages_keep` and let the next daily run rotate the excess out,
or delete old `*.messages.dump` files from `backups/` directly. The name ends
in `.messages.dump`, which a schema-change dump
(`looper-<database>-<UTC stamp>.dump`) cannot match, so rotating one database
cannot delete the other's files. Rotation deletes only those message backups.
Schema-change dumps, other databases and any other name stay. Omit `messages`,
or set `"off"`, and serve does not take this backup and does not delete one.
A failed attempt is not retried until a day later, or at the next start when
the newest copy is already a day old. Restore a message backup into a database
that already has the source's chats. The backups directory is owner-only; an
existing directory with group or other permissions is tightened to 0700
before a backup is written.

Without a usable `pg_dump`, or when the backup fails, serve exits before it
changes anything. A bridge upgrade refuses `looper serve --skip-backup`. A
schema change that is not that upgrade may still warn and proceed with
`--skip-backup`; do not use it here. The upgraded schema must not be opened by
an older binary. To roll back, stop the new service, leave the upgraded
database unchanged, and restore the verified schema-change backup into a separate
database (it has the `source_events` schema and not its rows):

```bash
pg_restore --no-owner --dbname '<isolated-database-url>' <file>
```

Point the guarded older release at that restored database. Do not restore over
the upgraded database and do not downgrade it. A schema-only dump or a config
export cannot restore history. In Docker, `pg_restore` targets that separate
database, not the live one. Set `[backup]` in the ops file and
restart: `service install` does not copy these as variables.

### Upgrading across v2.13.165

v2.13.165 contains every historical migration and remains the fixed bridge.
An installation older than it must upgrade to v2.13.165 first and be started
once. This release then accepts that completed bridge database, or a current
schema. A later 2.13 checkout does not move the boundary. The first release
after these removals is v2.14.0; the release tooling sets the number.

While the installation is still on v2.13.165, finish the steps this binary no
longer performs:

- Start `looper serve` once, and import any configuration you still need, so
  the bridge markers are recorded.
- Run `looper config init-ops`, then `looper service install`, so the unit
  uses the private ops file and an explicit `--runtime-root`.
- Replace a leftover `~/.loopx` directory and a `com.loopx.serve` unit on
  v2.13.165. This release does not move the directory or replace that unit.
- Set `LOOPER_TELEGRAM_BOT_TOKEN` (or the channel's `bot_token_env`).
  `service install` still copies `LOOPX_TELEGRAM_BOT_TOKEN` for one release.
- Save the scheduler minimum in Settings. This release uses the stored
  `scheduler.min_interval_seconds` or the built-in 300 seconds. It does not
  read `LOOPER_SCHEDULE_MIN_INTERVAL_SECONDS`.
- Stop and drain the old process before switching binaries.
- Open the dashboard once from the same origin, so the browser finishes the
  cache writes for this origin.

A database that only passes the upgrader does not prove those filesystem,
service, prompt or browser steps. Existing user files and historical rows
stay. The upgrader is one conversion after the verified backup. It does not
replay a historical migration chain.

Old configuration files are imported on v2.13.165, that installation and
database are upgraded, and this release exports `looper-config/v4`. A
disposable v2.13.165 installation can do the import. v2.13.165 may export v3;
exporting again there does not produce v4. This release rejects any other
format, and it rejects a retired layer `model` or `effort` and a retired
provider `protocols`, `base_url` or `models`, before it writes. A task
comparison accepts `looper-prompt-eval/v2` and `looper-prompt-eval/v3` (a new
run writes v3); a dialog comparison accepts only `looper-manager-dialogs/v2`.

An empty database runs the current schema once and records
`post_bridge_baseline`. A current database does not replay that DDL.
`seeds.sql` is applied on every start and does not change saved choices.
Rollback restores that schema-change backup into a separate database (no
`source_events` rows), then points the guarded older release at that database.

The dashboard, Telegram, Lark and the CLI stay supported, including compact
v1 operations and the `loopercli` aliases. Feature-off, shared and in-place
behavior, the future-schema guard, the current `LegacyProviderSpec` and
`LegacyAgentProfile` projections, `use_runtime_default`, referenced custom
runtimes, capability probes, stable conversation identities, incomplete usage
and output handling, `DeliveryResult` safety and isolation stay as they are.
An existing database keeps its name (often `loopx`). There is no default
database URL; `looper config init-ops` writes
`postgresql://localhost:5432/loopx` only when nothing names one, and says so.
[NOTICE](NOTICE) keeps the attribution to upstream LoopX.

## Architecture

### Agent Tiers

| Tier | Module | Role |
|---|---|---|
| **Manager** | `looper/agents/tiers/manager.py` | User-facing steward: chat, and projects, tasks and schedules through its platform tools; a default Manager plus scenario Managers |
| **TaskRouter** | `looper/agents/tiers/task.py` | Task lifecycle: a started task gets its Planner at once, with no limit on how many run |
| **Planner** | `looper/agents/tiers/planner.py` | Step decomposition, dispatch, verification |
| **WorkerPool** | `looper/agents/tiers/worker.py` | Runs Workers and Reviewers on their Agent Profiles' runtimes, within each task's limits, and streams their events to the task's activity |
| **Scheduler** | `looper/agents/scheduler.py` | Fires each project's schedules: a full task per firing, started at once; missed fires run once, an overlapping firing is skipped or queued, a run past its timeout is stopped; a gate command decides whether a run is worth a task, a failed run's input goes to the next, a daily budget, and messages with two alerts to Telegram or Lark |

All inter-agent communication flows through a typed async **MessageBus** with
`MessageEnvelope` routing.

### Database

PostgreSQL is a hard startup dependency. An empty database runs
`looper/db/schema.sql` once. A current database is not initialized again. A
recognized v2.13.165 bridge database is upgraded once. Tables by area:

| Area | Tables | What they hold |
|---|---|---|
| Projects and tasks | `projects`, `tasks`, `task_steps`, `task_plans`, `task_profile_overrides` | Projects with their default directory, background and execution settings; tasks, their Planner's plan and steps, and the Agent Profile a task chose for a role |
| Schedules | `schedules`, `schedule_profile_overrides`, `schedule_runs`, `schedule_notifications` | A project's schedules (time rule and zone, requirement, gate, run policies, budgets, whom to tell, Agent Profiles), each firing's run with its gate output, task, outcome and cost, and every message about them |
| Task memory and knowledge | `task_journal`, `project_documents`, `project_document_drafts` | The journal code writes as a task runs; a project's knowledge documents and the drafts waiting for your review |
| Agents and settings | `agent_runtimes`, `llm_providers`, `llm_provider_secrets`, `agent_profiles`, `agent_setting_layers`, `role_configs`, `agent_sessions` | Runtimes, providers (their API keys kept apart) and Agent Profiles; the settings layers; each role's prompt and limits; the sessions the Manager and Planners resume |
| Capability catalog | `library_items`, `library_files`, `library_mcp_servers`, `library_installs` | Plugins, skills and MCP servers with their files or server configuration, and where each is installed |
| Runs and conversations | `llm_records`, `llm_record_events`, `activity`, `chat_messages` | Every agent run with its usage, cost and stream events; each task's activity feed; chat history |
| System | `system_settings`, `channel_configs`, `schema_migrations`, `schema_fingerprint` | Shared settings, the Telegram and Lark channels, the current baseline marker (`post_bridge_baseline`; a completed bridge also has `file_state_import`), and the hash of the schema last applied (which tells serve to back up before a change) |

The main tables are described column by column in
[Data Persistence](docs/architecture/agent-system.md#data-persistence).

### Web Dashboard

Single-page React app served from `web/dist/` on port 8767; an installed
release wheel serves the copy packaged with it.

| Page | Features |
|---|---|
| **Dashboard** | What is happening now: task counts by group (each opening the filtered Tasks page), the agents running now, each active project's running tasks, Workers and Reviewers, the schedules (next fires, failing ones, today's skips), today's spend, and a warning when a component is unhealthy |
| **Chat** | Talk to a Manager, or to a running task's Planner (a message reaches it as a supplement to the task); with the Manager selected, its conversations by channel (dashboard chat, Lark, Telegram), the Lark and Telegram ones read-only; SSE streaming |
| **Tasks** | Task list, project, status and schedule filters, a Scheduled badge on the tasks a schedule created, create/start/stop/delete controls |
| **Project** | One project's overview, knowledge documents, its own skills and installs, the Agent Profiles and other agent settings its roles override, its schedules (rule, next fire times, enable, Run now, run history) and its settings |
| **Task Detail** | Config editor (init status), overview, pipeline DAG, the task's agent room, agents (each role's Agent Profile and limits, the Planner's roles, what each step ran on), sessions, conversation; each Agent Timeline row has a **History** button |
| **User Gates** | Every task's gates, open by default, filtered by state, project and whether they wait for you; answer one in place |
| **Runs** | Each role's sessions and run history (a Manager `/new` shows as a new session), each run opening its history; no configuration, a link to the role in Settings → Roles |
| **Schedules** | Every project's schedules, filtered by project and status, each with its switch, Run now and Delete; a schedule's page shows its settings, alerts, today's spend and its run history. New schedules and edits are on the project's Schedules tab |
| **Agent history** | One agent's launch command, full transcript (text, thinking, tool calls and results) and activity; follows a running agent and flags one with no output for 2 minutes |
| **Settings** | A folding group at the bottom of the sidebar, one page each: **LLM Providers**; **Agent Runtimes** (read-only: each runtime type, found on the server's PATH or not, with Re-detect, and the planned ones); **Agent Profiles** (runtime, provider and model, the roles each can run and where it is used); **Roles** (one collapsible row for the shared defaults, then one per role with its overrides, prompt and limits); **Workflows**; **Managers**; **API clients**; **Skills & MCP**; **Channels**; **Chat**; **Scheduler**; **Knowledge vault**; **Request recording**; **Local gateway**; **Import / Export** |

#### Install as an app

On macOS or Windows, open the dashboard in Chrome or Edge over HTTPS (or
`localhost` / `127.0.0.1` on the server's machine). In Chrome, click the address
bar's **Install** icon, or **⋮ → Cast, save, and share → Install page as app**.
In Edge, click **App available → Install** in the address bar. Looper opens in
its own window; pin its icon to the macOS Dock or Windows taskbar to reopen it.
Sign in as usual. The server must stay running; the app has no offline mode.
Reload the window after upgrading Looper to load the new dashboard.

To uninstall, use the app window's menu → **Uninstall Looper** in Chrome,
or open `edge://apps` → Looper → **Details → Uninstall** in Edge. This removes
the browser app, not the Looper server or its stored tasks.

### HTTP API

The dashboard uses operator authentication: on the server's machine `looper dashboard` opens a signed-in browser
with a one-time link; any browser can also sign in with the user name and password set by
`looper auth set-password`. A new installation gets a random user name and password on its first start:
`looper service install` shows them once, `looper auth show-password` shows them again until you change the
password (`looper auth set-password --generate` makes a new pair). A server that listens on an address other than
loopback does not start without a password. Sign-in sessions persist across restarts for 7 days;
`looper auth sign-out-everywhere` ends them all. Programs use an operator Bearer token or an API client
token; client management is operator-only. Migrated v1 operations below use POST with a JSON body and return
200 `{status: "ok", result: ...}` (`OpOk`), or a typed error; see the reference for client confirmations.
The main route groups:

| Group | Endpoints | Purpose |
|---|---|---|
| Status | `POST /api/v1/system/{status,overview}` | System health and the startup self-check (`checks`); the Dashboard's overview of what is happening now |
| Projects | `POST /api/v1/project_admin/{list,create,update,delete}`, `POST /api/v1/project_knowledge/{list,add,get,update,delete,drafts,confirm_draft,discard_draft}` | Create, edit and delete projects; their knowledge documents and drafts |
| Tasks | `POST /api/v1/tasks/{page,create,detail,delete,...}`, `POST /api/v1/ops/task_control/{start,stop,cancel,restart,start_over}` | List and create tasks (in a project, with optional `profile_overrides`), read one, start, stop, cancel, delete; activity and its SSE stream |
| Schedules | `POST /api/v1/schedule_admin/<action>` | Create, edit, enable and delete a project's schedules; list every project's; run one now; its run history and messages; a rule's next fire times |
| Catalog and installs | `POST /api/v1/catalog_items/...`, `POST /api/v1/catalog_sources/...`, `POST /api/v1/installs/...`, `POST /api/v1/project_skills/...` | Plugins, skills and MCP servers: import, upload, git, write, edit, delete; install them globally or in a project |
| Agent settings | `POST /api/v1/agent_settings/{get,update_system,update_role}`, `POST /api/v1/project_agent_settings/{get,update,update_role}`, `POST /api/v1/roles/{list,get,update,reset_prompt}` | The settings layers, each field with its effective value and source; each role's prompt and limits |
| Allowed profiles | `POST /api/v1/allowed_profiles/{get,replace}` | Read or replace a project's Planner profile allowlist; an empty list is unrestricted |
| Registry | `POST /api/v1/registry/view`, `POST /api/v1/runtimes/probe`, `POST /api/v1/provider_accounts/...`, `POST /api/v1/profiles/{create,update,delete,prompt_preview}`, `POST /api/v1/ops/models/...`, `POST /api/v1/models/get` | Runtime types and the built-in runtimes (Re-detect probes one); register, edit and delete providers (API keys masked) and Agent Profiles, each with where it is used |
| Configuration transfer | `POST /api/v1/config/export`, `POST /api/v1/config/import_upload`, `POST /api/v1/config/import_apply`, `POST /api/v1/config/import_cancel` | Download the configuration file; upload one, preview it, then apply or cancel |
| Chat | `POST /api/v1/operator_chat/{send,targets,sessions,messages,save_message,reply_events,thread_events,turn,stop}` | Talk to the Manager or a running task's Planner; the Manager's conversations by channel; history and SSE stream |
| Runs | `POST /api/v1/runs/{list,get,events,for_task,usage}` | Every agent run with its launch command, usage, cost and events; one agent's spending and context |
| Channels | `POST /api/v1/channel_configs/...`, `POST /api/v1/channels/{status,people}` | Telegram and Lark settings, the Telegram bot token (never returned) and sender allowlists; the Lark bot's status, refused senders and people search |

The [HTTP API reference](docs/architecture/agent-system.md#http-api) describes
the endpoints with their fields and errors.

## Configuration

### Ops file

Deployment settings live in `<runtime root>/ops/server.toml` (by default
`~/.looper/ops/server.toml`). The supported installed path is this private
file plus an explicit `--runtime-root`. `--config /path` on `looper serve`,
`doctor`, `config init-ops` and `service install` names another file. Agent
configuration export and import are `loopercli config`, against the running
service. Edit the file and restart the server to apply a change.
Looper writes it atomically. It must be a regular file (not a symlink), owned
by you, mode 0600, in a directory of yours with mode 0700. Nothing is
expanded: no variable, no `~`, no include. An unknown key, a value of the
wrong type or a bad value stops the command; the message names the key and
never shows the value.

| Key | Required | Meaning |
|---|---|---|
| `database.url` | Yes | PostgreSQL connection string. Without one, `looper serve` and `doctor` do not start, and say to run `looper config init-ops` or edit the file. `loopercli config export` and `import` need that running server |
| `server.host` | No | Address to bind (default `127.0.0.1`) |
| `server.port` | No | Port (default 8767) |
| `server.public_url` | No | The dashboard's address as people open it (for example `https://looper.example.com`), for the links that task-end notices and schedule messages send to Telegram and Lark; unset, the server's own `http://<host>:<port>`. An invalid value stops `looper serve` from starting |
| `server.allowed_hosts` | No | File only. Host names, besides IP addresses, `localhost` and the `public_url` host, that may reach a server listening on a non-loopback address (for example `["mac.local"]`); any other Host name is answered with 403 |
| `server.log_level` | No | `debug`, `info`, `warning` or `error` (default `info`) |
| `server.loop_stack_seconds` | No | Seconds an event-loop block lasts before the server logs the loop thread's stack (default `1.0`, up to `5.0`; file only). Must not be below `server.loop_count_seconds` |
| `server.loop_count_seconds` | No | Seconds from which an event-loop block is counted, without a stack, in one `loop blocks` summary line per minute that has any (count, longest block, top innermost frames; default `0.25`, from `0.1`; file only) |
| `backup.pg_dump` | No | `pg_dump` to use instead of the one on `PATH`; its major version must be at least the server's |
| `backup.command` | No | An argv array whose stdout is the dump; `{dbname}` and `{user}` are filled in from the database URL |
| `backup.verify_command` | No | An argv array that reads the dump on stdin and lists it like `pg_restore --list`; derived from `backup.command` when that is `docker exec ... <container> pg_dump ...`, else the local `pg_restore` |
| `operator_notes.root` | No | Absolute path of the directory where the operator's Claude Code keeps project notes |
| `projects.root` | No | Absolute parent directory for new projects created without a directory: each gets its own directory under it. File only, unset by default |
| `agent_host.keeper` | No | `"off"` (default) or `"on"`. On, each Worker and Reviewer run is held by a keeper process that outlives a planned restart, so `looper service upgrade` can upgrade the control plane without ending running agents (launchd, or a systemd unit installed with `KillMode=process`). Needs one `looper serve` per database. File only; restart to apply |
| `runtimes.pi` | No | `"runner"` (default) or `"cli"`. Pi profiles run on the SDK runner (Node 22.19+, pi 1.3.x). `"cli"` opts out onto the Pi CLI. File only, read once at startup; restart to apply. A runner that cannot start names the cause and this opt-out |
| `runtimes.dsh` | No | `"runner"` (default), `"cli"` or `"sdk"`. `"runner"` puts DSH profiles on the SDK runner (Node 22.19+, dsh 0.2.2-rc.5). `"cli"` opts out onto the DSH CLI. `"sdk"` starts one `dsh --profile sdk` process per session for a plain prompt and does not run those profiles on the runner or the CLI; it stays off unless the file says `"sdk"`. File only, read once at startup; restart to apply. A runner that cannot start names the cause and the `"cli"` opt-out. Resident and worker sessions each have a ceiling of `min(8, available memory / measured process-tree RSS)`, using the 256 MiB `--max-old-space-size` cap until a tree has been measured. A real role is refused until the composition capability flag is set |

Each setting comes from the first of these: an explicit flag (`--host`,
`--port`, or `--verbose`, which sets `server.log_level` to `debug`), the
file, then the old variable from the environment until the file names that
setting (`LOOPER_DATABASE_URL`, `LOOPER_PUBLIC_URL`, `LOOPER_PG_DUMP`,
`LOOPER_BACKUP_CMD`, `LOOPER_BACKUP_VERIFY_CMD`, `LOOPER_OPERATOR_NOTES_ROOT`,
and the `LOOPX_*` names of the first four; the notes root and the verify
command take only the `LOOPER_` prefix), then the same name in the checkout's
`.env`, then the built-in default. There is no default database URL. Each use
of an old variable logs a deprecation warning that names the variable and
never its value. The supported installed path is the private ops file plus
`--runtime-root`. The runtime root is `--runtime-root`, else
`LOOPER_RUNTIME_ROOT` (deprecated, and warned; `LOOPX_RUNTIME_ROOT` the same
way), else `~/.looper`. The file never names the runtime root. `.env` is not
put into Looper's environment: only those old settings are read from it, and
any other key in it (for example a channel token variable) is ignored and
named in a warning. `runtimes.pi` and `runtimes.dsh` are file only: the
built-in default is `"runner"`, and `"cli"` in the ops file is the opt-out.
`runtimes.dsh` may also be `"sdk"`. Claude Code uses the Claude Code CLI.

To move an existing install, run `looper config init-ops` once. It writes the
file from the values in effect, mode 0600, and refuses to overwrite a file
that exists. With nothing configured it writes the old default
`postgresql://localhost:5432/loopx` and says so. Remove the old variables from
the shell and from `.env`, then run `looper service install` again if you use
the service. Until then `looper serve` keeps working from the variables, with
the warnings.

The scheduler minimum is not an ops setting. `looper serve` uses the stored
`scheduler.min_interval_seconds`, or the built-in 300 seconds when none is
saved. It does not read `LOOPER_SCHEDULE_MIN_INTERVAL_SECONDS`. A schedule
with a gate uses `min(60, value)`. The next save of a rule uses the value.

**Child processes.** Every process the server starts (an agent's runtime and
the MCP servers it starts, a schedule gate, a probe, and a git, ps or
lark-cli helper) starts from an allowlist of the server's environment
(`looper/child_env.py`: system paths, locale, XDG, the SSH agent, git
identity and config, proxies and certificates, and the runtimes' login
variables) plus what Looper sets for that child (a provider binding, the
agent's settings variables, an MCP token, a gate's run variables). The
database URL, under either name, `PGPASSWORD`, any `LOOPER_*` or `LOOPX_*`
variable and every other variable are not passed. A database backup gets that
set plus libpq's `PG*` variables, Docker's variables, and `PGPASSWORD` from
the URL for `pg_dump`. An agent that needs another variable takes it from its
settings (Settings, or a project layer). The login variables on the allowlist
are why a CLI signed in on this machine, or given an API key that way, still
authenticates.

This keeps secrets out of the children's environments. It is not a sandbox.
Agents run as the server's user, so an agent with a shell can still read the
files that user can read: the ops file, the operator token, a `.env`, the
service unit. Isolating that needs a separate OS user or a sandbox, which is
not done.

Channel credentials stay out of the source. The Telegram bot token goes in
its Settings field (stored in the database) or in the server's environment
(`looper service install --env NAME`), and Lark's credentials stay in
`lark-cli` (see [Channels](#channels)).

### Channels

The web chat is always on. Telegram and Lark are built in and need no
command-line flags: enable and configure them on the dashboard **Settings**
page. Settings are saved in the database and read when the server starts, so
restart `looper serve` after changing them. The Telegram bot token is stored
apart from the settings and never returned by the API or exported.

| Channel | Settings fields | Also needed |
|---|---|---|
| Telegram | **Bot token**: the token from BotFather, stored apart and shown only as saved. `bot_token_env`: the env var read when no token is saved (default `LOOPER_TELEGRAM_BOT_TOKEN`). `allowed_user_ids`: the numeric Telegram user IDs that may talk to the bot. | Nothing else, or the token in that env var. |
| Lark (lark-cli) | `profile`: the lark-cli profile, which chooses the app and the bot (empty: lark-cli's active one). `allowed_open_ids`: the senders' Lark `open_id` (`ou_...`) for that app; Settings → Channels finds them by name or email and lists refused senders to allow. Direct messages, and in group chats only messages that @-mention the bot. | `lark-cli` on PATH and signed in; it receives and sends the messages, and the channel checks the bot at startup. |

- Each Manager can have its own Telegram or Lark bots: Settings → Channels →
  Add a bot; enter its token or app secret there (an added bot never reads the
  environment). A bot's Manager is fixed when it is added; restart to apply.
- Every agent has every tool and runs without permission prompts, so the
  Manager can run any command on this machine. Each channel therefore passes on only
  the senders it lists: anyone else's message is dropped and logged (sender
  id only) with no reply. A channel with an empty or malformed list does not
  start, and the Settings page says why. `LOOPX_TELEGRAM_ALLOWED_USERS` no
  longer applies.
- `lark-cli` holds the Lark credentials; the channel's `profile` (or
  lark-cli's active profile) decides which app it acts as (`lark-cli whoami`).
  Open_ids differ per app, so the allowlist remembers the app it was made for
  and the channel does not start under another one until it is rebuilt.
- While the Manager works on a message from a listed sender, the bot reacts to
  it (👀 in a Telegram private chat, 「Get」 in Lark) and shows one status
  message that it edits in place; the answer and the task's progress come as
  messages of their own.
- In a Lark group, the bot answers only an @-mention from a listed sender,
  replying to that message, and sends the task's progress and its end notice
  to the group, @-mentioning the requester. Other group messages are ignored.
- A task asked for in Telegram or Lark tells that chat when it completes or
  fails, with a link to the task (see `server.public_url`). Telegram private
  chats and Lark conversations are stored, shown read-only on the Chat page and
  included in a new Manager session's resume brief.
- Send `/new` (the whole message) in the web chat, Lark or Telegram to start a
  new Manager session: the next message, from any channel, starts with a clean
  context. The web chat's **New session** button sends it. Running tasks are
  not affected.
- A channel that fails to start is logged, and the dashboard keeps running.

### Agent Configuration

Every role (Manager, Planner, Workers, Reviewers) runs an **agent**: a
runtime, an LLM provider and a model, kept as an **Agent Profile** in
Settings → Agent Profiles and selected in Settings → Roles.

- A **runtime** is an agent CLI of a type Looper has an adapter for: Claude
  Code, Codex, Cursor Agent, Grok, Coco (TRAE CLI), OMP, Pi or DSH. Runtimes
  are built in: Looper finds each one on the server's PATH and probes its
  version and capabilities; Settings → Agent Runtimes shows them and can
  Re-detect one. A different binary comes from the server's PATH. The Model
  API runtime runs in-process, with no executable, and runs only the Manager.
- Pi and DSH profiles run on their SDK runners by default (Node 22.19+, pi
  1.3.x, dsh 0.2.2-rc.5). Claude Code uses the Claude Code CLI. To use the CLI
  for one of those two, set `[runtimes] pi = "cli"` or
  `[runtimes] dsh = "cli"` in the ops file and restart. The setting is read
  once at startup. A runner that cannot start names the cause and that
  opt-out; the CLI path is only that explicit setting. `[runtimes] dsh = "sdk"`
  is a third value: one `dsh --profile sdk` process per session answers a plain
  prompt and does not run profiles on the runner or the CLI. It is off unless
  the file says so. Manager, Planner, Worker, Reviewer and consult are refused
  until the composition capability flag is set. Resident sessions and worker sessions
  each have a ceiling of `min(8, available memory / cost)` (8 when available memory
  cannot be read). `cost` is the largest measured RSS of a running session's process
  tree, or the 256 MiB `--max-old-space-size` cap on that process's node command line
  when no tree has been measured. The cap is not in the process environment. On macOS,
  available memory is vm_stat Pages free + Pages inactive + Pages speculative, times
  `hw.pagesize`, minus a 256 MiB reserve. On Linux it is `MemAvailable` minus that
  reserve. A start that does not fit returns `CAPACITY`. A full resident class, or a
  resident start that does not fit, stops an idle resident in that class first. A
  resident in a turn, or one waiting on other work, is not idle, and a worker start
  does not stop a resident. A stdout
  line that is not a JSON-RPC frame ends that process. No host handler is
  registered: a request from the server is answered with JSON-RPC `-32601`
  (Method not found) and a log line. Shutdown sends `shutdown`, closes stdin,
  then ends the process tree with SIGTERM and, after three seconds, SIGKILL.
  Startup sweeps processes recorded by pid and start time under the runtime
  root and leaves a reused pid alone. Platform tools, admission, the read-only
  guard, plugins and cancel have no effect on this path yet. A message sent
  while a turn is running is kept for the next turn; it is not steered into
  the running turn.
- A **provider** is where the agent's requests go: the protocols it serves,
  its models and their prices, and how it authenticates, with the runtime's
  own login or with an API key, which the API never returns.
- The built-in agent `claude-code/opus` (Claude Code, its own login, `opus`)
  runs every role that nothing else selects an agent for.

**Layered settings.** Four settings, the harness prompt, the agent (with its
model and effort), environment variables and a per-run spend cap, resolve
through four layers, a later layer winning:

| Layer | Edited in | Applies to |
|---|---|---|
| System | Settings → Roles, Shared defaults | Every agent |
| Role | Settings → Roles, a role's overrides | One role everywhere: the Manager, the Planner, Workers or Reviewers |
| Project | The project's Agent Profiles tab, All roles in this project | The project's Planner, Workers and Reviewers |
| Role in project | The same tab, the role's row | One of those roles in one project |

The Manager spans every project, so only the first two layers apply to it. A
task can also choose the Agent Profile of its Planner, Workers or Reviewers when
it is created (`profile_overrides`); that choice wins over every layer, for that
task only. The effort is the agent's: to run a role with another effort, select
an agent that has it. A field no layer sets keeps its built-in default, and the dashboard shows
each field's value with the layer it came from. Environment variables are not
for secrets: a name that looks like a credential is refused. A change applies
from each agent's next run or turn. See
[Harness, profile and environment](docs/architecture/agent-system.md#harness-profile-and-environment)
for the details.

**Role configuration.** Settings → Roles also edits each role's own fields
(`role_configs`):

- **system_prompt**: The role prompt, what this kind of agent is responsible
  for; the harness goes before it, and the prompt can be reset to the
  recommended one
- **max_turns**: Conversation turn limit (0 = unlimited)
- **timeout_seconds**: The limit on one run or turn (0 = no limit). For
  Workers it is one run's total time (default 86400); output does not extend
  it. Workers apply both limits from the next step on

Concurrency is per task: nothing limits how many tasks run, and a task runs at
most so many of its Workers and Reviewers at once (16 and 8 by default). The
default for every task is set per role in Settings → Roles; a task sets its own
on its Agents tab, and a schedule gives the tasks it creates theirs.

## Task Lifecycle

```
init ──→ pending ──→ assigned ──→ running ──→ completed
  │                                 │
  │ (start)                      (stop)
  │                                 ↓
  └──────────────────────────── stopped ←── failed
                                    │
                                 (start)
                                    ↓
                                 pending → ...

cancelled ← running  (cancel; (start) runs it again too)
```

- **init**: Created from UI, user reviews and edits config before starting
- **Work directory**: every task runs in its `work_dir` (an absolute path or
  one starting with `~/`), else its project's default directory. A task with
  neither cannot be created or started, and the directory is created if
  missing. When the Manager creates a task from chat, it takes the directory
  from the conversation and asks you if neither is known.
- **stopped**: Paused, state preserved, can resume
- **cancelled**: Ended on request; starting it again goes on from its saved
  plan, and starting it over plans it anew

## Development

```bash
# Type-check frontend
cd web && npx tsc --noEmit

# Build frontend
npx vite build

# Run server (auto-applies schema)
uv run looper serve
```

## Releases

Each release's changes are in [CHANGELOG.md](CHANGELOG.md). Maintainers
publish a release with the procedure in
[docs/releases/README.md](docs/releases/README.md).

## License

Apache License 2.0. See [LICENSE](LICENSE).
