#!/bin/bash
# Measurement only. Maximum of each sampled column.
f=$1
awk -F, 'NR>1 {n++; if($2>d)d=$2; if($3>w)w=$3; if($4>tb)tb=$4; if($5>tf)tf=$5; if($6>m)m=$6; if($7>nd)nd=$7}
 END {printf "PGCAT samples=%d data_mb_max=%d wal_mb_max=%d temp_bytes_max=%d temp_files_max=%d mem_sampled_max_mb=%d databases_max=%d\n", n, d, w, tb, tf, m/1048576, nd}' "$f"
