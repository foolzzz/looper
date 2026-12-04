#!/bin/bash
# Measurement only. Every 10 s one CSV row for the database container until it is gone.
# Usage: pg_peak_sampler.sh <container id> <out csv>
pg_id=$1
out=$2
echo "epoch,data_mb,wal_mb,temp_bytes,temp_files,mem_bytes,databases" > "$out"
while docker exec "$pg_id" true 2>/dev/null; do
  row=$(docker exec -e PGPASSWORD=postgres "$pg_id" sh -c '
    d=$(du -sm "$PGDATA" 2>/dev/null | cut -f1)
    w=$(du -sm "$PGDATA/pg_wal" 2>/dev/null | cut -f1)
    t=$(psql -h 127.0.0.1 -U postgres -Atc "SELECT coalesce(sum(temp_bytes),0) || chr(44) || coalesce(sum(temp_files),0) || chr(44) || count(*) FROM pg_stat_database" 2>/dev/null)
    m=$(cat /sys/fs/cgroup/memory.current 2>/dev/null || echo 0)
    echo "${d:-0},${w:-0},${t:-0,0,0},${m}"' 2>/dev/null) || row=""
  if [ -n "$row" ]; then
    IFS=, read -r d w tb tf nd m <<< "$row"
    echo "$(date +%s),$d,$w,$tb,$tf,$m,$nd" >> "$out"
  fi
  sleep 10
done
