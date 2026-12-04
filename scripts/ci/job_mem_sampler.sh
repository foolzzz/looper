#!/bin/bash
# Measurement only. Every 5 s: the job cgroup's memory split (anon / page cache / shmem) and resident memory summed by
# kind of process. The process list at the highest memory.current goes to the second file. Runs until the job ends.
# Usage: job_mem_sampler.sh <out csv> <top file>
out=$1
top=$2
echo "epoch,current,anon,file,shmem,pytest_main_kb,xdist_workers_kb,n_workers,serve_kb,n_serve,other_kb,n_other" > "$out"
best=0
while true; do
  cur=$(cat /sys/fs/cgroup/memory.current 2>/dev/null || echo 0)
  anon=$(awk '$1=="anon"{print $2}' /sys/fs/cgroup/memory.stat 2>/dev/null)
  file=$(awk '$1=="file"{print $2}' /sys/fs/cgroup/memory.stat 2>/dev/null)
  shmem=$(awk '$1=="shmem"{print $2}' /sys/fs/cgroup/memory.stat 2>/dev/null)
  ps -eo rss=,args= > "$out.ps" 2>/dev/null
  kinds=$(awk '{r=$1; $1=""; a=$0
    if (a ~ /execnet|xdist/) {w+=r; nw++}
    else if (a ~ /pytest/) {m+=r}
    else if (a ~ /looper (serve|agents)|looper\.agents\.serve|-m looper/) {s+=r; ns++}
    else {o+=r; no++}}
    END {printf "%d,%d,%d,%d,%d,%d,%d", m, w, nw, s, ns, o, no}' "$out.ps")
  echo "$(date +%s),$cur,${anon:-0},${file:-0},${shmem:-0},$kinds" >> "$out"
  if [ "${cur:-0}" -gt "$best" ]; then
    best=$cur
    { echo "current=$cur anon=${anon:-0} file=${file:-0} shmem=${shmem:-0}"; sort -rn "$out.ps" | head -12 | cut -c1-200; } > "$top"
  fi
  sleep 5
done
