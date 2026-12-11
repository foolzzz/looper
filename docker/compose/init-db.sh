#!/usr/bin/env bash
(
    set -euo pipefail
    LOOPER_INIT_PASSWORD="$(cat /run/secrets/looper_db_password)"
    export LOOPER_INIT_PASSWORD
    psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv app_password LOOPER_INIT_PASSWORD
BEGIN;
CREATE ROLE looper LOGIN PASSWORD :'app_password';
ALTER DATABASE looper OWNER TO looper;
COMMIT;
SQL
)
