#!/bin/sh
# Runs inside the pool shard's PostgreSQL container (docker exec -i ... sh -s). Prints where the data directory's
# space is: WAL, per-database size, and the largest catalog and user relations of the biggest database.
# Numbers and relation names only; nothing here reads table contents.
export PGPASSWORD=postgres
q() { psql -h 127.0.0.1 -U postgres -At "$@" 2>/dev/null; }
echo "pg_wal_mb=$(du -sm "$PGDATA/pg_wal" | cut -f1) base_mb=$(du -sm "$PGDATA/base" | cut -f1)"
echo "databases (mb):"
q -c "SELECT datname || ' ' || pg_database_size(datname) / 1048576 FROM pg_database ORDER BY pg_database_size(datname) DESC LIMIT 4"
big=$(q -c "SELECT datname FROM pg_database ORDER BY pg_database_size(datname) DESC LIMIT 1")
echo "biggest database $big: schemas=$(q -d "$big" -c "SELECT count(*) FROM pg_namespace WHERE nspname LIKE 'looper_test_%'")"
echo "largest catalog relations (mb):"
q -d "$big" -c "SELECT relname || ' ' || pg_total_relation_size(oid) / 1048576 FROM pg_class WHERE relnamespace = 'pg_catalog'::regnamespace AND relkind = 'r' ORDER BY pg_total_relation_size(oid) DESC LIMIT 4"
echo "largest user relations by name, summed over schemas (mb, count):"
q -d "$big" -c "SELECT relname || ' ' || sum(pg_total_relation_size(oid)) / 1048576 || ' x' || count(*) FROM pg_class WHERE relnamespace > 16384 AND relkind = 'r' GROUP BY relname ORDER BY sum(pg_total_relation_size(oid)) DESC LIMIT 6"
