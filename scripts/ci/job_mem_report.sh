#!/bin/bash
# Measurement only. Usage: job_mem_report.sh <csv> <top file>
awk -F, 'NR>1 {n++; if($2>c)c=$2; if($3>a)a=$3; if($4>f)f=$4; if($5>s)s=$5; if($7>w)w=$7; if($8>nw)nw=$8; if($9>sv)sv=$9; if($10>ns)ns=$10; if($6>m)m=$6}
 END {printf "PGCAT job samples=%d current_max_mb=%d anon_max_mb=%d file_max_mb=%d shmem_max_mb=%d workers_rss_max_mb=%d n_workers_max=%d serve_rss_max_mb=%d n_serve_max=%d main_rss_max_mb=%d\n", n, c/1048576, a/1048576, f/1048576, s/1048576, w/1024, nw, sv/1024, ns, m/1024}' "$1"
sed 's/^/PGCAT jobtop /' "$2" 2>/dev/null | head -14
