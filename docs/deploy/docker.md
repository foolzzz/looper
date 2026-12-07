# Deploy Looper with Docker Compose

## Install

Use Docker Engine and the Compose v2 plugin. From the root of the Looper checkout, create two different passwords in a private directory. Compose mounts the files into the containers, where PostgreSQL and UID 10001 need to read them. Keep the directory private on the host.

```sh
mkdir -m 700 docker/secrets
openssl rand -hex 32 > docker/secrets/postgres_admin_password
openssl rand -hex 32 > docker/secrets/looper_db_password
chmod 0444 docker/secrets/postgres_admin_password docker/secrets/looper_db_password
docker compose up -d --wait
docker compose ps
```

The first start builds the Looper image locally. PostgreSQL initializes its named volume (`database`), creates the database and gives a dedicated non-superuser role ownership. Looper creates its schema and applies migrations during serve. No separate schema command is needed. The database has no published port. Looper uses the `runtime` named volume (`/var/lib/looper`) for runtime state, mounts the `agent-clis` named volume (`/var/lib/looper-agent-clis`) for first-start CLI downloads, and listens at http://127.0.0.1:8767 on the host. Copy `.env.example` to `.env` to change the host port, time zone, secret directory, or first-start CLI download flags. Keep that file and all secrets out of Git and the image. Schedules keep their own time zones.

For an image already loaded into Docker, set `LOOPER_IMAGE` to the image reference and `LOOPER_PULL_POLICY=never`. Keep a single Looper instance per database and runtime volume. Mount any persistent project data through a dedicated volume or a narrowly scoped mount with permissions for UID/GID 10001. For remote access use an HTTPS reverse proxy and configure `[server]` settings in the runtime volume’s `ops/server.toml` (`public_url`, allowed hosts and trusted proxies). Keep sign-in enabled. Values in the ops file take precedence over environment defaults.

## First sign-in and API access

Open http://127.0.0.1:8767/login (or your configured port). Retrieve the generated username and password in a trusted terminal and sign in.

```sh
docker compose exec looper looper auth show-password --runtime-root /var/lib/looper
docker compose exec looper looper auth set-password --runtime-root /var/lib/looper --user YOUR_USERNAME
```

The second command prompts for a new password and removes the stored plaintext. Looper logs the first-install instructions without logging the credentials. The operator token works as a Bearer credential for direct loopback calls inside the Looper container. Use a scoped client token for regular integrations through the published port.

```sh
docker compose exec looper cat /var/lib/looper/operator-token
```

A reused runtime volume with a token and no valid sign-in password must be repaired before it can listen on the container’s non-loopback address. Use the same Compose project to generate a password on that volume.

```sh
docker compose run --rm --no-deps --entrypoint looper looper auth set-password --generate --runtime-root /var/lib/looper
docker compose up -d --wait looper
```

## Configure a runtime

In **Settings → LLM Providers**, add an API-key account and select its endpoint protocol, URL and model. Enter the key in the Provider settings. In **Settings → Agent Profiles**, use that model with the **API** runtime, then assign the profile under **Settings → Roles** or in the project’s profiles. Keep keys in Provider configuration. For OAuth CLIs in the base image (see [Agent CLIs in the image](#agent-clis-in-the-image)) or a derived image, log in inside the container as UID 10001 and persist each CLI’s login directory on a writable persistent volume (or mount a writable volume at `/home/looper`). Never mount the host HOME, a host credential directory or the host keychain.

To smoke-test with a fake runtime and no provider account, build `looper:local`, then run the isolated fixture. It uses a synthetic Planner and Worker, a separate database and a fake Telegram endpoint. Both image arguments can point to the local image for this smoke test.

```sh
docker compose build looper
docker/acceptance/upgrade.sh --previous-image looper:local --candidate-image looper:local
```

## Agent CLIs in the image

The image preinstalls `codex`, `dsh` (with Node.js), and `grok`. Exact versions for both preinstalled and first-start CLIs are pinned in `docker/agent-clis.json` (copied into the image at `/usr/share/looper/agent-clis.json`).

Claude Code and agy are not included in this image. On first start, the container downloads them from their official sources into a persistent volume; each tool is subject to its own license terms, which the operator running the container accepts. Set LOOPER_INSTALL_CLAUDE_CODE=0 or LOOPER_INSTALL_AGY=0 to skip either download.

Compose mounts the named volume `agent-clis` at `/var/lib/looper-agent-clis` (separate from the `runtime` volume at `/var/lib/looper`), and the image puts `/var/lib/looper-agent-clis/bin` on `PATH`. On startup (`docker/compose/start.py` under Compose, or `/usr/local/bin/looper-container-entrypoint` when running the image directly), the installer downloads enabled first-start CLIs into `/var/lib/looper-agent-clis/bin` and records their state in `/var/lib/looper-agent-clis/state.json`; later container starts reuse the installed binaries without downloading again. `LOOPER_INSTALL_CLAUDE_CODE` and `LOOPER_INSTALL_AGY` default to `1` in `.env.example`, `compose.yaml`, and the image; copy `.env.example` to `.env` and set either variable to `0` (or pass it in the container environment) to skip that download.

If the container starts offline, a download fails (including a checksum mismatch), or a download is skipped, Looper still starts normally. Looper reads `/var/lib/looper-agent-clis/state.json` and shows the affected runtime as unavailable with the reason and a manual install command.

The image contains no login state or credentials, and runs as UID/GID 10001 with `HOME=/home/looper`. The default `compose.yaml` does **not** persist `/home/looper`, so CLI logins written under `/home/looper` are lost when the container is recreated. To keep logins across container replacement, either mount a writable persistent volume at `/home/looper` (writable by UID/GID 10001), or set `CODEX_HOME`, `GROK_HOME`, and `CLAUDE_CONFIG_DIR` to paths on a persistent volume. Because `agy` keeps its login under the home directory (Looper resolves it via `HOME` and strips `GEMINI_CLI_HOME`), persisting an `agy` login requires mounting a writable volume at `/home/looper`. Log in inside the running container as UID 10001. Never mount the host `HOME`, a host credential directory, or the host keychain.

- **`codex`.** Run `docker compose exec looper codex login --device-auth` and finish the browser sign-in with the printed one-time code (enable device code login in your ChatGPT security or workspace settings if needed). Check status with `docker compose exec looper codex login status` and sign out with `docker compose exec looper codex logout`. Login state is written to `$CODEX_HOME/auth.json` (defaults to `/home/looper/.codex/auth.json`, which is ephemeral unless `/home/looper` is mounted or `CODEX_HOME` points to a persistent volume). You can also configure an API key in **Settings → LLM Providers**.
- **`dsh`.** No interactive CLI login is needed for Looper runs. Configure the API key in **Settings → LLM Providers**; Looper runs `dsh` with private state under `/var/lib/looper` (on the `runtime` volume) and passes the configured key at launch. Outside Looper, standalone `dsh` reads `$DSH_HOME/.credentials.yaml` (defaults to `/home/looper/.dsh/.credentials.yaml`) or `DEEPSEEK_API_KEY`.
- **`grok`.** In Looper, `grok` uses its own OAuth login (`grok-login`) only; API keys in **Settings → LLM Providers** are not supported (and Grok API-key environment variables are cleared at launch). Run `docker compose exec looper grok login --device-auth` and follow the printed URL and code in a browser. Sign out with `docker compose exec looper grok logout`. Login state is written to `$GROK_HOME/auth.json` (defaults to `/home/looper/.grok/auth.json`, which is ephemeral unless `/home/looper` is mounted or `GROK_HOME` points to a persistent volume).
- **`claude` (Claude Code).** For subscription OAuth, run `docker compose exec looper claude auth login` and follow the printed browser instructions; check status with `docker compose exec looper claude auth status` and sign out with `docker compose exec looper claude auth logout`. On Linux, login state is written under `CLAUDE_CONFIG_DIR` (`$CLAUDE_CONFIG_DIR/.credentials.json`, defaulting to `/home/looper/.claude/.credentials.json` along with `/home/looper/.claude/` and `/home/looper/.claude.json`, which are ephemeral unless `/home/looper` is mounted or `CLAUDE_CONFIG_DIR` points to a persistent volume). You can also configure an API key in **Settings → LLM Providers**, or pass a token generated with `claude setup-token` in `CLAUDE_CODE_OAUTH_TOKEN`.
- **`agy` (Antigravity CLI).** `agy` uses its own Google Sign-In OAuth login only. Run `docker compose exec looper agy` and open the printed Google Sign-In authorization URL in a browser; run `/logout` inside `agy` to sign out. In a container without a system keyring, `agy` stores its login state under `/home/looper` (alongside `~/.gemini/`), and Looper resolves it via `HOME` while stripping `GEMINI_CLI_HOME`; mount a writable persistent volume at `/home/looper` so the login survives container replacement.

## Derived image: Claude Code

From the repository root, build the base and then the example. Use the same Compose project and database secrets as in [Install](#install).

```sh
LOOPER_IMAGE=looper:local docker compose -f compose.yaml build looper
docker build -t looper:claude-code - < docker/examples/claude-code/Dockerfile
export COMPOSE_FILE=compose.yaml:docker/examples/claude-code/compose.override.yaml
docker compose up -d --no-build --wait
```

Use this example when you want Claude Code baked into a local derived image instead of downloaded on first start. The example uses the native Linux CLI and runs as UID/GID 10001. Pass `--build-arg LOOPER_BASE=<image-reference>` to the second command to use another locally available Looper base. The override selects the derived image, sets `LOOPER_INSTALL_CLAUDE_CODE=0` and `LOOPER_INSTALL_AGY=0` to disable first-start downloads, and adds the `claude_config` volume at `/var/lib/looper-cli/claude` (`CLAUDE_CONFIG_DIR`). Keep using it for subsequent Compose commands.

- **API key.** Enter the key in **Settings → LLM Providers**, configure the endpoint and model, then select **Claude Code** for the model's Agent Profile. Assign that profile to the appropriate role.
- **OAuth.** Use a Claude Code profile backed by the `claude-subscription` provider. In the same Compose project, run `docker compose exec looper claude auth login` once and follow the browser instructions. Check with `docker compose exec looper claude auth status`. Claude Code stores the Linux login under `CLAUDE_CONFIG_DIR` on the writable volume, which survives container replacement. Use the same login command when Claude Code asks you to renew it. See [Claude Code credential management](https://code.claude.com/docs/en/authentication#credential-management).

Never mount the host HOME, a host credential directory or the host keychain. Keep credentials out of build arguments, build contexts and image layers.

To sign out, run `docker compose exec looper claude auth logout`. To reset the login and other Claude Code configuration on the volume, sign out, then run `docker compose rm -sf looper`. Remove only the volume named `<project>_claude_config` with `docker volume rm`, using the actual Compose project name. Run `docker compose up -d --no-build --wait` to recreate the volume and then log in again.

To update the CLI, edit `CLAUDE_VERSION` and both Linux SHA-256 values in the example Dockerfile using the versioned [Anthropic release manifest](https://storage.googleapis.com/claude-code-dist-86c565f3-f756-42ad-8dfa-d59b1c096819/claude-code-releases/2.1.332/manifest.json) for the new version. Rebuild the image and recreate the Looper container with the same named volume. GitHub Actions checks the example on native amd64 and arm64 using a synthetic provider.

## Back up and upgrade

For operator API calls in the steps below, define this function in your shell. For example, call `looper_api system/drain '{"scope":"runs","timeout_seconds":1200}'` to start draining and `looper_api system/drain_status '{}'` to poll.

```sh
looper_api() {
  docker compose exec -T looper python - "$1" "$2" <<'PY'
import sys
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

token = Path("/var/lib/looper/operator-token").read_text().strip()
request = Request(
    "http://127.0.0.1:8767/api/v1/" + sys.argv[1],
    data=sys.argv[2].encode(),
    headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
)
with build_opener(ProxyHandler({})).open(request, timeout=10) as response:
    print(response.read().decode())
PY
}
```

1. Before the maintenance window, stage and verify the old and new images by digest. Record the old version, Compose project, volume names and tasks to observe. Pause external writers and command schedules that can write. Wait for already-running commands to finish. Agent drain still admits command schedules.
2. With the old container running and an operator Bearer token, send `POST /api/v1/system/drain` with `{"scope":"runs","timeout_seconds":1200}`. POST `{}` to `/api/v1/system/drain_status` every 10 seconds. Check blockers and continue polling until `phase=drained`. The runs scope waits for Workers and Reviewers. Polling renews admission’s 30-second lease, so keep polling until stop begins.
3. If blockers remain after 20 minutes, POST `{}` to `/api/v1/system/drain_cancel` and reschedule. If the window must proceed, explicitly accept interruption and record the run IDs and any external writes. Stop with `docker compose stop looper`, then check the exit code and logs for a normal exit, the 15-second application deadline or Docker SIGKILL. With PostgreSQL still running and writers paused, make a full database archive and a matching runtime volume snapshot.
4. Set `LOOPER_IMAGE` to the verified target digest, set `LOOPER_PULL_POLICY=never` for the staged image, and run `docker compose up -d --no-deps --wait looper`. Wait for readiness and migration completion. Use `POST /api/v1/tasks/detail`, `POST /api/v1/runs/for_task` and `POST /api/v1/runs/get` to check task, retry and run state. Review external effects before resuming writers and schedules. The replacement starts with admission open.

Use the PostgreSQL 16 client inside the database container. Record roles and grants separately. Archive the runtime volume and any dedicated project or configuration volumes at the same maintenance point.

```sh
umask 077
docker compose exec -T postgres pg_dump -U postgres -Fc looper > looper.dump
docker compose exec -T postgres pg_restore --list < looper.dump
docker compose run --rm --no-deps -T --entrypoint tar looper -C /var/lib/looper -cf - . > looper-runtime.tar
```

Protect and encrypt the archives and test a restore with outbound channels disabled in an isolated database and runtime volume before upgrading. The automatic pre-migration backup omits source event rows. Keep the full dump above.

## Recover after a forced stop

Keep the `database` and `runtime` named volumes. Check migration and backup logs, then retry the same version after resolving the failure. If rolling back, first save the failed candidate’s database and runtime state. Restore the matching pre-upgrade backups to separate volumes and start the old image against the restored schema. Reconcile writes that happened after the backup point before restoring traffic.

The service settles unfinished run records as interrupted and may redispatch a saved step with a new run ID and an existing workspace. Check outbox receipts, remote Git refs and commits, and existing PR comments before manual retries. A sent outbox receipt with the same channel and business key can be reused. A new key, a direct send or an operation outside the outbox may repeat an external write.

During graceful shutdown, the Telegram outbox stops claiming rows and waits for sends already in the transport to record a successful response. Telegram outboxes share up to five seconds within the service's 15-second shutdown budget. A committed `sent` receipt retains its message ID. A row still in `sending` with an attempt timestamp becomes `uncertain` on restart. The message may already be in the chat, and the outbox never resends it. A claim without an attempt timestamp is released during shutdown or returned to `pending` on restart, and the next start sends it once.

Lark retries an interrupted send with the original idempotency key only while both limits are still open. The 15-minute delivery deadline starts at `created_at` (`DELIVERY_DEADLINE`, 900 seconds), and the one-hour deduplication window starts at `first_possible_at` (`KEYED_DEDUPE_WINDOW`, 3600 seconds). A limit closes when its age reaches that number. For an interrupted send, the delivery deadline closes first.

## Not supported yet

- Published Looper registry images.
- Task containers. Disable an imported task-container guard and reconcile previously paused containers before switching.
- Bubblewrap confinement.
