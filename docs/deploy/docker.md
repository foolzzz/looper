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

The first start builds the Looper image locally. PostgreSQL initializes its named volume, creates the database and gives a dedicated non-superuser role ownership. Looper creates its schema and applies migrations during serve. No separate schema command is needed. The database has no published port. Looper uses a second named volume for runtime state and listens at http://127.0.0.1:8767 on the host. Copy `.env.example` to `.env` to change the host port, time zone or secret directory. Keep that file and all secrets out of Git and the image. Schedules keep their own time zones.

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

In **Settings → LLM Providers**, add an API-key account and select its endpoint protocol, URL and model. Enter the key in the Provider settings. In **Settings → Agent Profiles**, use that model with the **API** runtime, then assign the profile under **Settings → Roles** or in the project’s profiles. Keep keys in Provider configuration. For a derived image that includes an OAuth CLI, log in inside the container as UID 10001 and persist the CLI’s login directory in a dedicated writable volume, one per CLI. Never mount the host HOME, a host credential directory or the host keychain.

To smoke-test with a fake runtime and no provider account, build `looper:local`, then run the isolated fixture. It uses a synthetic Planner and Worker, a separate database and a fake Telegram endpoint. Both image arguments can point to the local image for this smoke test.

```sh
docker compose build looper
docker/acceptance/upgrade.sh --previous-image looper:local --candidate-image looper:local
```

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

Keep both named volumes. Check migration and backup logs, then retry the same version after resolving the failure. If rolling back, first save the failed candidate’s database and runtime state. Restore the matching pre-upgrade backups to separate volumes and start the old image against the restored schema. Reconcile writes that happened after the backup point before restoring traffic.

The service settles unfinished run records as interrupted and may redispatch a saved step with a new run ID and an existing workspace. Check outbox receipts, remote Git refs and commits, and existing PR comments before manual retries. A sent outbox receipt with the same channel and business key can be reused. Unconfirmed Telegram sends become uncertain after a restart. Lark may retry within its supported deduplication window. A new key, a direct send or an operation outside the outbox may repeat an external write.

## Not supported yet

- Published Looper registry images.
- Agent CLIs in the base image.
- Task containers. Disable an imported task-container guard and reconcile previously paused containers before switching.
- Bubblewrap confinement.
