#!/usr/bin/env bash
# Run on Unraid. LabLoom reads the resulting files through a read-only mount.
set -euo pipefail
export LC_ALL=C
umask 022

output=${LABLOOM_HOST_OUTPUT:-/run/labloom-host}
proc_root=${LABLOOM_PROC_ROOT:-/proc}
install -d -m 0755 "$output"
exec 9>"$output/.collector.lock"
if ! flock -n 9; then
  printf '%s\n' 'LabLoom host collector is already running.' >&2
  exit 0
fi

cpu_totals() {
  awk '/^cpu / {
    for (i = 2; i <= 9 && i <= NF; i++) total += $i
    printf "%.0f %.0f\n", total, $5 + $6
    exit
  }' "$proc_root/stat"
}

sample_gpu() {
  local gpu_command=(intel_gpu_top -J -s 2000 -o -)
  if [[ -n ${LABLOOM_INTEL_DEVICE:-} ]]; then
    gpu_command+=(-d "$LABLOOM_INTEL_DEVICE")
  fi
  while true; do
    if command -v intel_gpu_top >/dev/null; then
      # Keep only per-engine utilization. Client identities never enter the mount.
      "${gpu_command[@]}" 9>&- | awk '
        /^[[:space:]]*"engines"[[:space:]]*:[[:space:]]*\{/ {
          match($0, /^[[:space:]]*/); level = RLENGTH
          active = 1
          engine = ""
          next
        }
        active {
          match($0, /^[[:space:]]*/)
          if (RLENGTH == level && $0 ~ /^[[:space:]]*}/) {
            for (kind in busy) printf "%s=%s ", kind, busy[kind]
            print ""
            fflush()
            for (kind in busy) delete busy[kind]
            active = 0
            next
          }
          if ($0 ~ /"[^"]+"[[:space:]]*:[[:space:]]*\{/) {
            engine = $0
            sub(/^[[:space:]]*"/, "", engine)
            sub(/".*$/, "", engine)
            if (engine ~ /^Video(\/[0-9]+)?$/) engine = "video"
            else if (engine ~ /^Render\/3D(\/[0-9]+)?$/) engine = "render"
            else if (engine ~ /^(Blitter|Copy)(\/[0-9]+)?$/) engine = "copy"
            else if (engine ~ /^VideoEnhance(\/[0-9]+)?$/) engine = "enhance"
            else engine = ""
          }
          if (engine != "" && $0 ~ /"busy"[[:space:]]*:[[:space:]]*[0-9]+([.][0-9]+)?[[:space:]]*[,}]?[[:space:]]*$/) {
            value = $0
            sub(/^.*"busy"[[:space:]]*:[[:space:]]*/, "", value)
            sub(/[[:space:],}]+$/, "", value)
            if (!(engine in busy) || value + 0 > busy[engine] + 0) busy[engine] = value
          }
        }
      ' 9>&- | while IFS= read -r sample; do
        printf '%s\n' "$sample" > "$output/.gpu.tmp"
        mv -f -- "$output/.gpu.tmp" "$output/gpu"
      done 9>&- || :
    fi
    sleep 10
  done
}

# Give the GPU pipeline its own process group so shutdown stops every worker.
set -m
sample_gpu 9>&- &
gpu_worker=$!
cleanup() {
  kill -- "-$gpu_worker" 2>/dev/null || :
  wait "$gpu_worker" 2>/dev/null || :
}
trap cleanup EXIT
trap 'exit 0' INT TERM
total=''
idle=''
while [[ ! $total =~ ^[0-9]+$ || ! $idle =~ ^[0-9]+$ ]]; do
  read -r total idle < <(cpu_totals) || true
  if [[ ! $total =~ ^[0-9]+$ || ! $idle =~ ^[0-9]+$ ]]; then
    total=''
    idle=''
    sleep 2
  fi
done
while sleep 2; do
  read -r next_total next_idle < <(cpu_totals) || continue
  [[ $next_total =~ ^[0-9]+$ && $next_idle =~ ^[0-9]+$ ]] || continue
  read -r memory_total memory_available < <(awk '
    /^MemTotal:/ { total = $2 }
    /^MemAvailable:/ { available = $2; found = 1 }
    END { if (total > 0 && found) print total, available; else exit 1 }
  ' "$proc_root/meminfo") || continue
  [[ $memory_total =~ ^[0-9]+$ && $memory_available =~ ^[0-9]+$ ]] || continue
  printf '%s %s %s %s\n' "$((next_total - total))" "$((next_idle - idle))" "$memory_total" "$memory_available" > "$output/.system.tmp"
  mv -f -- "$output/.system.tmp" "$output/system"
  total=$next_total
  idle=$next_idle
done
