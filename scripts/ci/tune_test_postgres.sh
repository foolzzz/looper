#!/bin/sh
# Throwaway test-database settings shared by the pool shards and the review-tests job.
#
# This list is the only copy. The two installs differ because the data directory does:
#   init-script   Pool shards. The data directory is a tmpfs, so docker restart runs initdb
#                 again and an ALTER SYSTEM would be discarded. Install zz-tune.sh where the
#                 entrypoint runs it while creating the new cluster.
#   alter-system  Review tests. The data directory is on disk and survives the restart, so an
#                 init script would not run. ALTER SYSTEM persists in the existing cluster.
# show-line prints the values actually in effect after that restart. When a minimum connection
# count is passed, the command fails if SHOW max_connections is below it.
set -eu

settings_conf() {
  cat <<'EOF'
max_locks_per_transaction = 1024
fsync = off
synchronous_commit = off
full_page_writes = off
max_wal_size = '1GB'
shared_buffers = '512MB'
max_connections = 400
autovacuum_naptime = '1s'
autovacuum_max_workers = 8
autovacuum_vacuum_cost_delay = 0
autovacuum_vacuum_threshold = 50
autovacuum_vacuum_scale_factor = 0.01
EOF
}

render_conf() {
  settings_conf
}

render_init() {
  printf '%s\n' '#!/bin/sh' 'cat >> "$PGDATA/postgresql.conf" <<CONF'
  settings_conf
  printf '%s\n' CONF
}

render_alter() {
  settings_conf | while IFS= read -r line; do
    [ -n "$line" ] || continue
    printf 'ALTER SYSTEM SET %s;\n' "$line"
  done
}

install_init_script() {
  container=$1
  tmp=$(mktemp)
  trap 'rm -f "$tmp"' EXIT
  render_init > "$tmp"
  chmod 755 "$tmp"
  docker cp "$tmp" "$container:/docker-entrypoint-initdb.d/zz-tune.sh"
}

alter_system() {
  container=$1
  sql=$(render_alter)
  [ -n "$sql" ]
  printf '%s\n' "$sql" | docker exec -i "$container" psql -U postgres -v ON_ERROR_STOP=1
}

show_setting() {
  container=$1
  name=$2
  # The caller restarts and waits until the final server is up, so the local socket is that server.
  docker exec "$container" psql -U postgres -Atc "SHOW ${name}"
}

show_line() {
  container=$1
  workers=$2
  minimum=${3:-}
  connections=$(show_setting "$container" max_connections)
  locks=$(show_setting "$container" max_locks_per_transaction)
  printf 'db-tuning: max_connections=%s max_locks_per_transaction=%s pytest_workers=%s\n' \
    "$connections" "$locks" "$workers"
  if [ -n "$minimum" ]; then
    case $connections in
      ''|*[!0-9]*)
        printf 'max_connections is not a whole number: %s\n' "$connections" >&2
        exit 1
        ;;
    esac
    if [ "$connections" -lt "$minimum" ]; then
      printf 'max_connections %s is below %s; the database tuning did not apply\n' \
        "$connections" "$minimum" >&2
      exit 1
    fi
  fi
}

usage() {
  printf '%s\n' \
    "usage: tune_test_postgres.sh render-conf | render-init | render-alter" \
    "       tune_test_postgres.sh init-script CONTAINER" \
    "       tune_test_postgres.sh alter-system CONTAINER" \
    "       tune_test_postgres.sh show-line CONTAINER WORKERS [MIN_CONNECTIONS]" >&2
}

cmd=${1:-}
case $cmd in
  render-conf) render_conf ;;
  render-init) render_init ;;
  render-alter) render_alter ;;
  init-script)
    [ "${2:-}" ] || { usage; exit 2; }
    install_init_script "$2"
    ;;
  alter-system)
    [ "${2:-}" ] || { usage; exit 2; }
    alter_system "$2"
    ;;
  show-line)
    [ "${3:-}" ] || { usage; exit 2; }
    show_line "$2" "$3" "${4:-}"
    ;;
  *)
    usage
    exit 2
    ;;
esac
